import asyncio
import copy
import dataclasses
import functools
import inspect
import json
import re
import time
import warnings
from asyncio import CancelledError
from collections.abc import Awaitable, Callable, Collection
from contextlib import asynccontextmanager
from contextvars import ContextVar, Token
from json import JSONDecodeError
from types import MappingProxyType
from typing import Any, AsyncIterator, Literal, Protocol, TypeVar, cast, runtime_checkable
from urllib.parse import urlsplit

import litellm
import structlog
from anthropic import NOT_GIVEN
from anthropic import APIConnectionError as AnthropicAPIConnectionError
from anthropic import APIStatusError as AnthropicAPIStatusError
from anthropic.types.beta.beta_message import BetaMessage as AnthropicMessage
from litellm.constants import COMPLETION_HTTP_FALLBACK_SECONDS
from litellm.litellm_core_utils.core_helpers import map_finish_reason
from litellm.llms.custom_httpx.http_handler import AsyncHTTPHandler
from litellm.types.router import AllowedFailsPolicy

# supports_tool_choice is not re-exported on the litellm module, whose __getattr__ raises for
# un-exported names — reading it as litellm.supports_tool_choice would AttributeError.
from litellm.utils import CustomStreamWrapper, ModelResponse, supports_tool_choice
from openai import APIConnectionError, APIError, APIStatusError, AsyncOpenAI, RateLimitError
from openai.types.chat.chat_completion_chunk import ChatCompletionChunk
from opentelemetry import trace as otel_trace
from pydantic import BaseModel

from skyvern.config import settings
from skyvern.constants import MAX_IMAGE_BLOCKS
from skyvern.exceptions import SkyvernContextWindowExceededError
from skyvern.forge import app
from skyvern.forge.forge_openai_client import ForgeAsyncHttpxClientWrapper
from skyvern.forge.sdk.api.llm.api_handler import LLMAPIHandler, dummy_llm_api_handler
from skyvern.forge.sdk.api.llm.config_registry import LLMConfigRegistry
from skyvern.forge.sdk.api.llm.custom_llm_registry import (
    CUSTOM_LLM_KEY_PREFIX,
    CUSTOM_LLM_LITELLM_PREFIXES,
    custom_llm_passthrough_parameters,
    is_custom_llm_blocked,
    is_custom_llm_key,
    is_custom_llm_owned_by_organization,
    raise_if_custom_llm_blocked,
)
from skyvern.forge.sdk.api.llm.exceptions import (
    BaseLLMError,
    CustomLLMNeedsResaveError,
    DuplicateCustomLLMProviderError,
    InvalidLLMConfigError,
    InvalidLLMResponseFormat,
    LLMContentFilteredError,
    LLMOutputTruncatedError,
    LLMProviderError,
    LLMProviderErrorRetryableTask,
    VisionModelRequiredError,
    WithheldProviderError,
    withhold_provider_text,
)
from skyvern.forge.sdk.api.llm.litellm_pricing import long_prompt_cost_multiplier, regional_pricing
from skyvern.forge.sdk.api.llm.litellm_prompt_cache import carry_openai_prompt_cache_fields, responses_http_client
from skyvern.forge.sdk.api.llm.litellm_transport import configure_litellm_transport
from skyvern.forge.sdk.api.llm.litellm_usage import use_anthropic_reported_thinking_tokens
from skyvern.forge.sdk.api.llm.model_usage import (
    ModelUsageEvent,
    _emit_direct_ember_model_usage,
)
from skyvern.forge.sdk.api.llm.ui_tars_response import UITarsResponse
from skyvern.forge.sdk.api.llm.us_only import (
    require_us_only_route,
    run_us_only_llm_key,
    us_only_route,
    us_only_twin,
)
from skyvern.forge.sdk.api.llm.utils import (
    is_content_filtered_response,
    is_image_message,
    is_truncated_response,
    llm_messages_builder,
    llm_messages_builder_with_history,
    loads_with_repair,
    parse_api_response,
    reaches_openai_itself,
    takes_openai_cache_marks,
    uses_only_anthropic_models,
)
from skyvern.forge.sdk.artifact.manager import BulkArtifactCreationRequest
from skyvern.forge.sdk.artifact.models import ArtifactType
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.core.hashing import diagnostic_fingerprint
from skyvern.forge.sdk.core.skyvern_context import EnrichTreeMode, SkyvernContext
from skyvern.forge.sdk.db.enums import is_manual_like_workflow_run_trigger_type
from skyvern.forge.sdk.experimentation.prompt_families import effective_prompt_schema_variant
from skyvern.forge.sdk.forge_log import (
    _generated_log_value,
    _model_log_value,
    exception_log_fields,
    is_generated_log_field,
)
from skyvern.forge.sdk.models import SpeculativeLLMMetadata, Step
from skyvern.forge.sdk.schemas.ai_suggestions import AISuggestion
from skyvern.forge.sdk.schemas.task_v2 import TaskV2, Thought
from skyvern.forge.sdk.settings_manager import SettingsManager
from skyvern.forge.sdk.trace import apply_context_attrs, traced, traced_span
from skyvern.schemas.llm import (
    LLMAllowedFailsPolicy,
    LLMConfig,
    LLMRouterConfig,
    LLMRouterModelConfig,
)
from skyvern.utils.image_resizer import Resolution, get_resize_target_dimension, resize_screenshots
from skyvern.utils.image_token_estimator import estimate_image_cost, estimate_image_tokens, provider_image_tokens
from skyvern.utils.secret_redaction import redact_secrets_from_text
from skyvern.utils.url_validators import validate_fetch_url

# Keep this server-only side effect out of the package __init__ so the legacy
# models shim can import without litellm. Legacy LLM calls enter this module.
configure_litellm_transport()
use_anthropic_reported_thinking_tokens()
carry_openai_prompt_cache_fields()

LOG = structlog.get_logger()
_HASHED_HREF_PLACEHOLDER = re.compile(r"\{\{\s*(_[0-9a-f]{64})\s*\}\}")


def _render_hashed_href_map(llm_content: str, hashed_href_map: dict[str, str]) -> str:
    return _HASHED_HREF_PLACEHOLDER.sub(lambda match: hashed_href_map.get(match.group(1), ""), llm_content)


# Transient upstream faults litellm maps to these subclass openai.APIError, NOT
# litellm.exceptions.APIError, so a bare `except litellm.exceptions.APIError` misses them.
# Bound at import (real litellm) so the except clauses stay resilient to a monkeypatched
# `litellm.exceptions` that only stubs APIError.
_TRANSIENT_LLM_DEPENDENCY_ERRORS: tuple[type[Exception], ...] = (
    litellm.exceptions.Timeout,
    litellm.exceptions.APIConnectionError,
    litellm.exceptions.ServiceUnavailableError,
    litellm.exceptions.InternalServerError,
)


# Counted by a log-based metric grouped by llm_key and outcome, so outcome must stay a closed set.
# Emitted once per call intent by the layer that owns its last retry: the handler seam, unless the
# caller re-issues the same request and emits it itself when it gives up.
LLM_RETRY_CHAIN_EXHAUSTED_MESSAGE = "LLM retry chain exhausted"
LLMExhaustionOutcome = Literal["provider_error", "rate_limited", "rejected", "unexpected"]

# A stopped run, or an input no retry can fix; neither is the provider giving out.
_NOT_LLM_EXHAUSTION: tuple[type[BaseException], ...] = (
    CancelledError,
    SkyvernContextWindowExceededError,
    litellm.exceptions.ContextWindowExceededError,
    InvalidLLMResponseFormat,
    InvalidLLMConfigError,
)
_STATUS_CODED_LLM_ERRORS = (
    APIStatusError,
    AnthropicAPIStatusError,
    litellm.exceptions.APIError,
    WithheldProviderError,
)
# A dead upstream can answer HTTP 200 with an empty body, which surfaces as a JSONDecodeError.
_LLM_TRANSPORT_ERRORS: tuple[type[BaseException], ...] = (
    APIConnectionError,
    AnthropicAPIConnectionError,
    TimeoutError,
    JSONDecodeError,
)


def llm_exhaustion_outcome(error: BaseException) -> LLMExhaustionOutcome | None:
    """None when the failure is not retry-chain exhaustion; otherwise the bounded outcome tag."""
    cause: BaseException | None = error
    seen: set[int] = set()
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        if isinstance(cause, _NOT_LLM_EXHAUSTION):
            return None
        if isinstance(cause, _STATUS_CODED_LLM_ERRORS):
            # Runs inside the caller's except block, so a provider error mapped without a status
            # must not raise here and replace the error being handled.
            status_code = cause.status_code
            if status_code == 429:
                return "rate_limited"
            if isinstance(status_code, int) and 400 <= status_code < 500 and status_code != 408:
                return "rejected"
            return "provider_error"
        if isinstance(cause, _LLM_TRANSPORT_ERRORS):
            return "provider_error"
        cause = cause.__cause__
    return "unexpected"


# Counted by a log-based metric over the duration receipt and the exhaustion receipt, grouped by
# fallback_outcome and the initial/final model groups, so every value comes from a closed set or the
# router config. Each fallback-eligible call intent lands in exactly one outcome.
LLM_CALL_DURATION_MESSAGE = "LLM API handler duration metrics"
LLMFallbackOutcome = Literal["primary", "same_model_backup", "recovered", "exhausted"]


def _group_provider_models(llm_config: LLMRouterConfig, group: str) -> set[str]:
    return {
        model
        for deployment in llm_config.model_list
        if deployment.model_name == group and (model := deployment.litellm_params.get("model"))
    }


def llm_served_fallback_outcome(
    llm_config: LLMConfig | LLMRouterConfig, served_model_group: str | None
) -> LLMFallbackOutcome | None:
    """How a served router call ended up; None when the serving group is unknown."""
    if not isinstance(llm_config, LLMRouterConfig) or served_model_group is None:
        return None
    if served_model_group == llm_config.main_model_group:
        return "primary"
    # A backup group that runs the primary's provider model (flex -> standard tier) is a retry on the
    # same model/provider, not a model/provider fallback.
    served_models = _group_provider_models(llm_config, served_model_group)
    if served_models and served_models <= _group_provider_models(llm_config, llm_config.main_model_group):
        return "same_model_backup"
    return "recovered"


def llm_fallback_log_fields(
    llm_config: LLMConfig | LLMRouterConfig | None, outcome: LLMFallbackOutcome | None
) -> dict[str, str]:
    # Only a config with a backup group is fallback-eligible; every other call stays out of the rate.
    if outcome is None or not isinstance(llm_config, LLMRouterConfig) or not llm_config.fallback_model_group:
        return {}
    return {"fallback_outcome": outcome, "initial_model_group": llm_config.main_model_group}


def emit_llm_retry_chain_exhausted(
    *,
    llm_key: str,
    error: BaseException,
    model: str | None,
    prompt_name: str | None,
    llm_config: LLMConfig | LLMRouterConfig | None = None,
) -> None:
    outcome = llm_exhaustion_outcome(error)
    if outcome is None:
        return
    LOG.warning(
        LLM_RETRY_CHAIN_EXHAUSTED_MESSAGE,
        llm_key=llm_key,
        outcome=outcome,
        model=model,
        prompt_name=prompt_name,
        **llm_fallback_log_fields(llm_config, "exhausted"),
    )


class _NoRedirectAsyncHTTPHandler(AsyncHTTPHandler):
    def create_client(self, *args: Any, **kwargs: Any) -> Any:
        client = super().create_client(*args, **kwargs)
        client.follow_redirects = False
        return client


def _custom_llm_client_timeout(timeout: Any) -> float:
    """The time limit in seconds for a client of ours. A saved model can hold any JSON value as its `timeout`."""
    try:
        seconds = float(timeout)
    except (TypeError, ValueError):
        seconds = 0
    # Without a usable value, the default of litellm's own clients. litellm itself refuses text that is not a number.
    return seconds if seconds > 0 else COMPLETION_HTTP_FALLBACK_SECONDS


@asynccontextmanager
async def _custom_llm_http_client(
    llm_key: str, llm_config: LLMConfig | LLMRouterConfig, timeout: Any
) -> AsyncIterator[AsyncOpenAI | AsyncHTTPHandler | None]:
    """The client for one litellm call to a custom LLM, closed after the call. None lets litellm pick its own."""
    if not is_custom_llm_key(llm_key) or not isinstance(llm_config, LLMConfig):
        yield None
        return

    litellm_params = llm_config.litellm_params or {}
    needs_openai_client = llm_config.model_name.startswith("openai/")
    # An SDK user's own LLMConfig has a custom key too. Unlike a saved model, it can name another provider (azure/...),
    # or leave api_base or api_key to litellm's own settings.
    if not llm_config.model_name.startswith(CUSTOM_LLM_LITELLM_PREFIXES) or (
        needs_openai_client and not (litellm_params.get("api_base") and litellm_params.get("api_key"))
    ):
        yield None
        return

    # litellm applies ssl_verify, and for Gemini the timeout too, only to a client of its own. Where a model needs a
    # public address, it needs a valid certificate too.
    allows_local_servers = SettingsManager.get_settings().ALLOW_CUSTOM_LLM_LOCAL_API_BASES
    http_handler = _NoRedirectAsyncHTTPHandler(
        timeout=_custom_llm_client_timeout(timeout),
        ssl_verify=litellm_params.get("ssl_verify") if allows_local_servers else None,
    )
    responses_token = responses_http_client.set(http_handler)
    try:
        if needs_openai_client:
            yield AsyncOpenAI(
                api_key=litellm_params.get("api_key"),
                base_url=litellm_params.get("api_base"),
                http_client=http_handler.client,
            )
        else:
            yield http_handler
    finally:
        responses_http_client.reset(responses_token)
        try:
            await http_handler.close()
        except Exception:
            LOG.warning("Failed to close custom LLM HTTP client", llm_key=llm_key, exc_info=True)


# Deduped once per process on purpose: the reasons are a fixed, low-cardinality set, and an
# unusable timeout shape recurs on every call.
_hard_deadline_disabled_reasons: set[str] = set()


def _log_unusable_hard_deadline_input(reason: str, value: Any) -> None:
    if reason in _hard_deadline_disabled_reasons:
        return
    _hard_deadline_disabled_reasons.add(reason)
    LOG.warning(
        "LLM hard deadline disabled for an unusable input",
        reason=reason,
        value_type=type(value).__name__,
        value=repr(value),
    )


# The openai SDK retries a failed attempt itself, and `timeout` applies per attempt, so one
# call may legitimately span (max_retries + 1) timeouts.
def _openai_client_attempts(openai_client: Any) -> int | None:
    max_retries = openai_client.max_retries
    if isinstance(max_retries, bool) or not isinstance(max_retries, int) or max_retries < 0:
        _log_unusable_hard_deadline_input("client_max_retries", max_retries)
        return None
    return max_retries + 1


# The provider timeout is an httpx read timeout — a gap between reads, which keep-alive bytes
# reset indefinitely. Returns the wall-clock budget for one call, or None when unenforceable.
def _llm_hard_deadline_seconds(timeout: Any, attempts: int | None) -> float | None:
    if not settings.ENFORCE_LLM_HARD_DEADLINE or attempts is None:
        return None
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
        _log_unusable_hard_deadline_input("timeout", timeout)
        return None
    deadline = attempts * float(timeout) + settings.LLM_HARD_DEADLINE_GRACE_SECONDS
    # Unreachable given the checks above and the ge=0 grace; kept so a future input can't slip a
    # non-positive deadline into asyncio.timeout, where it would cancel the call immediately.
    if deadline <= 0:
        _log_unusable_hard_deadline_input("deadline", deadline)
        return None
    return deadline


# Some libraries re-raise a JSONDecodeError built through __new__, which leaves `doc` unset.
def _json_error_body_length(error: JSONDecodeError) -> int | None:
    doc = getattr(error, "doc", None)
    return len(doc) if isinstance(doc, str) else None


def _dispatchable_deployments(llm_config: LLMRouterConfig) -> list[LLMRouterModelConfig]:
    """The deployments a router can actually serve a call from: the main group plus any fallback
    group. A deployment outside both is unreachable, so judging a call by it would be wrong.
    """
    groups = {llm_config.main_model_group}
    fallback_group = llm_config.fallback_model_group
    if isinstance(fallback_group, str):
        groups.add(fallback_group)
    elif fallback_group:
        groups.update(fallback_group)
    return [deployment for deployment in llm_config.model_list if deployment.model_name in groups]


def _endpoint_cannot_serve_responses_api(model: str | None, api_base: str | None) -> bool:
    """Whether an endpoint is one litellm's chat->responses bridge must not be used against.

    An explicit api_base points litellm at somewhere that is not guaranteed to implement
    /v1/responses, whatever the model is named; only OpenAI itself and Azure are known to serve it.
    Shared so the single-config and router-deployment checks cannot drift apart.
    """
    return bool(api_base) and not str(model or "").startswith("azure/") and not reaches_openai_itself(api_base)


async def _validate_custom_llm_api_base(llm_key: str, llm_config: LLMConfig | LLMRouterConfig) -> None:
    if not is_custom_llm_key(llm_key) or SettingsManager.get_settings().ALLOW_CUSTOM_LLM_LOCAL_API_BASES:
        return
    if not isinstance(llm_config, LLMConfig):
        raise InvalidLLMConfigError(llm_key)
    api_base = (llm_config.litellm_params or {}).get("api_base")
    if isinstance(api_base, str):
        await asyncio.to_thread(validate_fetch_url, api_base)


# Vertex returns this trafficType for flex-tier calls. litellm (through 1.88.1 and
# main) neither maps it nor applies tier pricing in completion_cost, so flex bills at
# standard; we halve it at the cost sites (flex = 50% of standard, Google Vertex SKU).
_VERTEX_FLEX_TRAFFIC_TYPE = "ON_DEMAND_FLEX"
_VERTEX_FLEX_COST_MULTIPLIER = 0.5

# litellm's ModelInfo schema has no field combining a service tier with the above-272k
# threshold, so get_model_info() drops our *_above_272k_tokens_flex keys and prices a
# flex-tagged, long-context OpenAI-direct GPT-5.6 call at the untiered standard rate.
_OPENAI_GPT5_6_MODEL_PREFIX = "gpt-5.6-"
_OPENAI_GPT6_MODEL_PREFIXES = ("gpt-6-", "gpt-6.1-")
_OPENAI_GPT5_6_LONG_CONTEXT_THRESHOLD = 272_000
_OPENAI_GPT5_6_FLEX_LONG_CONTEXT_MULTIPLIER = 0.5
# Kept in `_hidden_params` rather than on the response: `_hidden_params` is excluded from the
# model dump persisted as the LLM_RESPONSE artifact, so a tier we derived can never be read back
# as one the provider sent.
_SERVED_SERVICE_TIER_KEY = "skyvern_served_service_tier"
_SERVED_SERVICE_TIER_SOURCE_KEY = "skyvern_service_tier_source"
# litellm selects discounted price keys for these two values only; any other string falls through
# to standard pricing. Repairing a tier it cannot price would buy nothing and would put Vertex's
# SERVICE_TIER_FLEX — corrected separately via provider_specific_fields.traffic_type — on this path.
_PRICEABLE_SERVICE_TIERS = frozenset({"flex", "priority"})
# Provenance of the tier we report and price against. Absent means no tier was at stake, which
# is most traffic; keeping these scarce is what lets "unresolved" read as an alarm.
_SERVICE_TIER_REPORTED = "reported"
_SERVICE_TIER_INFERRED = "inferred"
_SERVICE_TIER_UNRESOLVED = "unresolved"

# Canonical span name for all LLM chokepoints. Milestone 1 of the agent
# profiling project — keep consistent so SigNoz aggregations can query across
# router / non-router / LLMCaller paths with a single filter.
LLM_REQUEST_SPAN_NAME = "skyvern.llm.request"
LLM_REQUEST_COMPLETED_EVENT = "llm.request.completed"

EXTRACT_ACTION_PROMPT_NAME = "extract-actions"
CHECK_USER_GOAL_PROMPT_NAMES = {"check-user-goal", "check-user-goal-with-termination", "check-user-goal-after-click"}
# GPT-5.6 and later bill an automatic cache write of the whole prompt at 1.25x input. Calls of these prompts read at
# most 3% of it back (a month of production), so only the parts that we mark are cached.
PROMPT_NAMES_WITHOUT_AUTOMATIC_CACHE = frozenset(
    {
        EXTRACT_ACTION_PROMPT_NAME,
        *CHECK_USER_GOAL_PROMPT_NAMES,
        "auto-completion-choose-option",
        "auto-completion-potential-answers",
        "check-phone-number-format",
        "custom-select",
        "decisive-criterion-validate",
        "extract-information",
        "extract-information-from-file-text",
        "extract-text-captcha-element",
        "parse-input-or-select-context",
        "single-click-action",
        "summarize-max-retries-reason",
        "surface-user-defined-errors",
        "taskv3-terminate-premise-check",
    }
)
# Prompts whose system prompt is identical across calls, so Anthropic can serve it from the prompt cache.
CACHED_SYSTEM_PROMPT_NAMES = {"failure_classifier_shadow"}
# In the check-user-goal templates, everything from the first of these sections on changes between calls.
_CHECK_USER_GOAL_PER_CALL_SECTIONS = (
    "\nAction History:\n",
    "\nIDs for emerging HTML elements\n",
    "\nElements on the page:\n",
)
VISION_REQUIRED_PROMPT_NAMES = {
    "extract-text-from-image",
    "workflow-copilot-video-perception",
    "workflow-copilot-video-secret-safety",
}
VISION_FALLBACK_PROMPT_NAMES = {
    "anthropic-cua",
    "css-shape-convert",
    "solve-arithmetic-captcha",
    "solve-dice-captcha",
    "ui-tars-system-prompt",
    *VISION_REQUIRED_PROMPT_NAMES,
}
# Prompts that carry a document's content: OCR of a page image, parsed file text, a PDF to split or fill,
# the text prompt block that workflows hand parsed file text to, an email that a prompt reads, and what
# somebody types to an AI employee or about their work.
DOCUMENT_CONTENT_PROMPT_NAMES = frozenset(
    {
        "email-filter-daily-summary",
        "employee-question-answer",
        "employee-responsibilities-change",
        "employee-responsibilities-from-description",
        "extract-forwarding-identifier",
        "extract-information-from-file-text",
        "extract-text-from-image",
        "match-email",
        "match-emails",
        "parse-otp-login",
        "pdf-fill-field-mapping",
        "pdf-fill-flat-placement",
        "split-pdf",
        "text-prompt",
    }
)
UNEXPECTED_LLM_ERROR_MESSAGE = "LLM request failed unexpectedly"


def _log_llm_error(message: str, error: Exception, prompt_name: str | None, /, **fields: Any) -> None:
    if prompt_name not in DOCUMENT_CONTENT_PROMPT_NAMES:
        LOG.exception(message, **fields)
        return
    # A provider rejection can quote the document it was sent, so neither its message nor its traceback is logged.
    status_code = getattr(error, "status_code", None)
    LOG.error(
        message,
        **fields,
        **exception_log_fields(error),
        status_code=status_code if isinstance(status_code, int) else None,
        error_message_fingerprint=diagnostic_fingerprint(str(error)),
    )


def _recorded_dispatch_error(error: Exception, arguments: dict[str, Any]) -> BaseException:
    # Only the span gets the stand-in: the caller sorts the provider's own error by its type.
    return WithheldProviderError(error) if arguments.get("prompt_name") in DOCUMENT_CONTENT_PROMPT_NAMES else error


_AsyncHandler = TypeVar("_AsyncHandler", bound=Callable[..., Awaitable[Any]])


def _withholds_document_provider_text(handler: _AsyncHandler) -> _AsyncHandler:
    signature = inspect.signature(handler)

    @functools.wraps(handler)
    async def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return await handler(*args, **kwargs)
        except (LLMProviderError, SkyvernContextWindowExceededError) as error:
            if signature.bind_partial(*args, **kwargs).arguments.get("prompt_name") in DOCUMENT_CONTENT_PROMPT_NAMES:
                withhold_provider_text(error)
            raise

    return cast(_AsyncHandler, wrapper)


# Default thinking budgets (configurable via env vars, can be overridden by THINKING_BUDGET_OPTIMIZATION experiment)
EXTRACT_ACTION_DEFAULT_THINKING_BUDGET = settings.EXTRACT_ACTION_THINKING_BUDGET
DEFAULT_THINKING_BUDGET = settings.DEFAULT_THINKING_BUDGET

# Gemini's default safety filters reject legitimate automation content, returning
# finish_reason=content_filter with empty output that breaks downstream JSON parsing.
# Disable them for agent LLM calls; drop_params=True strips this on non-Gemini providers.
GEMINI_SAFETY_SETTINGS: list[dict[str, str]] = [
    {"category": "HARM_CATEGORY_HARASSMENT", "threshold": "BLOCK_NONE"},
    {"category": "HARM_CATEGORY_HATE_SPEECH", "threshold": "BLOCK_NONE"},
    {"category": "HARM_CATEGORY_SEXUALLY_EXPLICIT", "threshold": "BLOCK_NONE"},
    {"category": "HARM_CATEGORY_DANGEROUS_CONTENT", "threshold": "BLOCK_NONE"},
]


def _set_llm_context_attrs(
    span: otel_trace.Span,
    *,
    screenshots: list[bytes] | None,
    is_speculative_step: bool,
) -> None:
    span.set_attribute("screenshots_included", bool(screenshots))
    span.set_attribute("screenshot_count", len(screenshots) if screenshots else 0)
    span.set_attribute("speculative", bool(is_speculative_step))


def _current_secret_values_for_redaction() -> set[str] | None:
    """None when the lookup failed: the call's prompt cannot be scrubbed, so its artifacts are not stored."""
    if not settings.ENABLE_SECRET_ARTIFACT_REDACTION:
        return set()

    try:
        context = skyvern_context.current()
        workflow_run_id = context.workflow_run_id if context else None
        secret_values = app.WORKFLOW_CONTEXT_MANAGER.get_secret_values_for_run(
            workflow_run_id, exclude_runtime_otp=True
        ) | app.WORKFLOW_CONTEXT_MANAGER.typed_codes_hidden_from_model(workflow_run_id)
    except Exception:
        LOG.warning(
            "Secret lookup failed; not storing this LLM call's artifacts",
            artifact_types=[
                "hashed_href_map",
                "screenshot_llm",
                "llm_prompt",
                "llm_request",
                "llm_response",
                "llm_response_parsed",
                "llm_response_rendered",
            ],
            exc_info=True,
        )
        return None
    return secret_values


def _current_placeholder_ids_for_redaction() -> frozenset[str]:
    """The run's registered placeholder ids, exempted from the scrub below.

    Both directions of the model boundary carry these tokens: the prompt offers them in place of
    credential values, and the model types them back for the run to resolve. Redacting one would
    break that round trip, so they are named here rather than matched by shape.
    """
    try:
        context = skyvern_context.current()
        return app.WORKFLOW_CONTEXT_MANAGER.registered_placeholder_ids_for_run(
            context.workflow_run_id if context else None
        )
    except Exception:
        return frozenset()


def _redact_prompt_text(text: str | None, secret_values: set[str], placeholder_ids: Collection[str] = ()) -> str | None:
    if text is None:
        return None

    text = skyvern_context.redact_new_account_passwords(text)
    if not secret_values:
        return text

    return redact_secrets_from_text(text, secret_values, placeholder_ids=placeholder_ids, match_after_escapes=True)


def _redact_content_blocks(
    blocks: list[Any], secret_values: set[str], placeholder_ids: Collection[str] = ()
) -> tuple[list[Any], bool]:
    redacted_blocks: list[Any] = []
    changed = False
    for block in blocks:
        redacted_block, block_changed = _redact_content_block(block, secret_values, placeholder_ids)
        redacted_blocks.append(redacted_block)
        changed = changed or block_changed
    return (redacted_blocks, True) if changed else (blocks, False)


def _redact_content_value(
    content: Any, secret_values: set[str], placeholder_ids: Collection[str] = ()
) -> tuple[Any, bool]:
    if isinstance(content, str):
        redacted_content = redact_secrets_from_text(
            content, secret_values, placeholder_ids=placeholder_ids, match_after_escapes=True
        )
        return redacted_content, redacted_content != content
    if isinstance(content, list):
        return _redact_content_blocks(content, secret_values, placeholder_ids)
    return content, False


def _redact_content_block(
    block: Any, secret_values: set[str], placeholder_ids: Collection[str] = ()
) -> tuple[Any, bool]:
    if not isinstance(block, dict):
        return block, False

    block_type = block.get("type")
    if block_type == "text":
        text = block.get("text")
        if not isinstance(text, str):
            return block, False
        redacted_text = redact_secrets_from_text(
            text, secret_values, placeholder_ids=placeholder_ids, match_after_escapes=True
        )
        if redacted_text == text:
            return block, False
        return {**block, "text": redacted_text}, True

    if block_type == "tool_result":
        content = block.get("content")
        redacted_content, content_changed = _redact_content_value(content, secret_values, placeholder_ids)
        if not content_changed:
            return block, False
        return {**block, "content": redacted_content}, True

    return block, False


def _redact_tool_calls(
    tool_calls: list[Any], secret_values: set[str], placeholder_ids: Collection[str] = ()
) -> tuple[list[Any], bool]:
    redacted_tool_calls: list[Any] = []
    changed = False
    for tool_call in tool_calls:
        if not isinstance(tool_call, dict):
            redacted_tool_calls.append(tool_call)
            continue
        function = tool_call.get("function")
        if not isinstance(function, dict):
            redacted_tool_calls.append(tool_call)
            continue
        arguments = function.get("arguments")
        if not isinstance(arguments, str):
            redacted_tool_calls.append(tool_call)
            continue
        redacted_arguments = redact_secrets_from_text(
            arguments, secret_values, placeholder_ids=placeholder_ids, match_after_escapes=True
        )
        if redacted_arguments == arguments:
            redacted_tool_calls.append(tool_call)
            continue
        redacted_function = {**function, "arguments": redacted_arguments}
        redacted_tool_calls.append({**tool_call, "function": redacted_function})
        changed = True
    return (redacted_tool_calls, True) if changed else (tool_calls, False)


def _redact_message_text_content(
    messages: list[dict[str, Any]] | None,
    secret_values: set[str],
    placeholder_ids: Collection[str] = (),
) -> list[dict[str, Any]] | None:
    messages = skyvern_context.redact_new_account_passwords(messages)
    if messages is None or not secret_values:
        return messages

    redacted_messages: list[dict[str, Any]] = []
    changed = False
    for message in messages:
        redacted_message = message
        content = message.get("content")
        if isinstance(content, str):
            redacted_content = redact_secrets_from_text(
                content, secret_values, placeholder_ids=placeholder_ids, match_after_escapes=True
            )
            if redacted_content != content:
                redacted_message = {**redacted_message, "content": redacted_content}
                changed = True
        elif isinstance(content, list):
            redacted_content_blocks, content_changed = _redact_content_blocks(content, secret_values, placeholder_ids)
            if content_changed:
                redacted_message = {**redacted_message, "content": redacted_content_blocks}
                changed = True
        tool_calls = message.get("tool_calls")
        if isinstance(tool_calls, list):
            redacted_tool_calls, tool_calls_changed = _redact_tool_calls(tool_calls, secret_values, placeholder_ids)
            if tool_calls_changed:
                redacted_message = {**redacted_message, "tool_calls": redacted_tool_calls}
                changed = True
        redacted_messages.append(redacted_message)
    return redacted_messages if changed else messages


def _recording_correlation_fields(
    recording_attempt_id: str | None,
    interpretation_session_id: str | None,
) -> dict[str, str]:
    fields: dict[str, str] = {}
    if recording_attempt_id is not None:
        fields["recording_attempt_id"] = recording_attempt_id
    if interpretation_session_id is not None:
        fields["interpretation_session_id"] = interpretation_session_id
    return fields


def _enrich_llm_span(
    span: otel_trace.Span,
    *,
    model: str,
    prompt_name: str,
    prompt_tokens: int,
    completion_tokens: int,
    reasoning_tokens: int = 0,
    cached_tokens: int = 0,
    latency_ms: int,
    llm_cost: float = 0.0,
    image_tokens: int = 0,
    image_cost: float = 0.0,
    image_count: int = 0,
    recording_attempt_id: str | None = None,
    interpretation_session_id: str | None = None,
    mark_completed: bool = True,
) -> None:
    """Set canonical attributes and optionally mark an LLM span completed.

    Call with ``mark_completed=False`` after receiving a billable response but
    before parsing it. If parsing fails, the tracing decorator records the error
    while the cost and recording correlation remain available on the span.
    """
    span.set_attribute("llm_model", model)
    span.set_attribute("prompt_tokens", prompt_tokens)
    span.set_attribute("completion_tokens", completion_tokens)
    span.set_attribute("reasoning_tokens", reasoning_tokens)
    span.set_attribute("cached_tokens", cached_tokens)
    span.set_attribute("latency_ms", latency_ms)
    span.set_attribute("cache_hit", bool(cached_tokens))
    span.set_attribute("llm_cost", llm_cost)
    span.set_attribute("image_tokens", image_tokens)
    span.set_attribute("image_cost", image_cost)
    span.set_attribute("image_count", image_count)
    # Gen AI OTEL semantic conventions — enables auto-dashboards in providers
    # that support the spec (Logfire, SigNoz gen_ai module).
    # https://opentelemetry.io/docs/specs/semconv/gen-ai/gen-ai-agent-spans/
    span.set_attribute("gen_ai.request.model", model)
    span.set_attribute("gen_ai.usage.input_tokens", prompt_tokens)
    span.set_attribute("gen_ai.usage.output_tokens", completion_tokens)
    span.set_attribute("gen_ai.usage.reasoning_tokens", reasoning_tokens)
    span.set_attribute("gen_ai.usage.cached_tokens", cached_tokens)
    span.set_attribute("gen_ai.usage.cost", llm_cost)
    recording_correlation = _recording_correlation_fields(recording_attempt_id, interpretation_session_id)
    for key, value in recording_correlation.items():
        span.set_attribute(key, value)
    ctx = skyvern_context.current()
    if ctx is not None and ctx.copilot_session_id is not None:
        span.set_attribute("ember.session_id", ctx.copilot_session_id)
    if not mark_completed:
        return
    span.set_attribute("status", "ok")
    span.add_event(
        LLM_REQUEST_COMPLETED_EVENT,
        attributes={
            "model": model,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "reasoning_tokens": reasoning_tokens,
            "cached_tokens": cached_tokens,
            "latency_ms": latency_ms,
            "llm_cost": llm_cost,
            "image_tokens": image_tokens,
            "image_cost": image_cost,
            "image_count": image_count,
            "prompt_name": prompt_name,
            **recording_correlation,
        },
    )


def _effective_reasoning_effort(parameters: dict[str, Any]) -> str | None:
    effort = parameters.get("reasoning_effort")
    return effort.get("effort") if isinstance(effort, dict) else effort


def _safe_model_dump_json(response: ModelResponse, indent: int = 2) -> str:
    """
    Call model_dump_json() while suppressing Pydantic serialization warnings.

    litellm's ModelResponse has Union types (Choices | StreamingChoices) that cause
    Pydantic to emit warnings during serialization. These are cosmetic and don't
    affect the serialized output.
    """
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", category=UserWarning, message=".*Pydantic.*Serializ.*")
        return response.model_dump_json(indent=indent)


def _consume_prompt_breakdown(context: SkyvernContext | None) -> dict[str, Any]:
    """Pop the per-prompt token breakdown stashed by prompt_engine / agent.py.

    Returns a flat dict suitable for `**` expansion into the LLM duration log
    call. Empty dict when no breakdown was set (covers prompts that don't
    render an HTML element tree). Always clears the stash so the next call
    can't inherit a stale value (SKY-9718).
    """
    if context is None or context.last_prompt_breakdown is None:
        return {}
    breakdown = context.last_prompt_breakdown
    context.last_prompt_breakdown = None
    return {
        "total_tokens_local": breakdown.get("total_tokens_local"),
        "prompt_template_name": breakdown.get("template_name"),
    }


def _llm_screenshots_for_call(
    screenshots: list[bytes] | None,
    llm_config: LLMConfig | LLMRouterConfig,
    context: SkyvernContext | None,
    prompt_name: str | None = None,
    step: Step | None = None,
) -> list[bytes] | None:
    if screenshots and prompt_name in VISION_REQUIRED_PROMPT_NAMES and not llm_config.supports_vision:
        raise VisionModelRequiredError()
    if not llm_config.supports_vision:
        return None
    if context and not context.llm_screenshots_enabled_for_prompt(
        is_vision_fallback_prompt=prompt_name in VISION_FALLBACK_PROMPT_NAMES,
        retry_index=step.retry_index if step else None,
    ):
        return None
    return screenshots


def _llm_screenshots_enabled_metric(
    llm_config: LLMConfig | LLMRouterConfig,
    context: SkyvernContext | None,
    prompt_name: str | None = None,
    step: Step | None = None,
) -> bool:
    if not llm_config.supports_vision:
        return False
    if context and not context.llm_screenshots_enabled_for_prompt(
        is_vision_fallback_prompt=prompt_name in VISION_FALLBACK_PROMPT_NAMES,
        retry_index=step.retry_index if step else None,
    ):
        return False
    return True


def _image_metrics_for_call(
    screenshots: list[bytes] | None, model: str | None, response: Any = None
) -> tuple[int, int, float, str | None]:
    """(image_count, image_tokens, image_cost, source) for the screenshots sent in one call.

    Prefers the provider's billed image tokens (Gemini/Vertex report them) and falls back
    to the deterministic estimator. Best-effort: failures degrade to zeros.
    """
    if not screenshots or not settings.LLM_IMAGE_COST_TRACKING_ENABLED:
        return 0, 0, 0.0, None
    try:
        billed_tokens = provider_image_tokens(response)
        if billed_tokens is not None:
            image_tokens, source = billed_tokens, "provider"
        else:
            image_tokens, source = estimate_image_tokens(screenshots, model or ""), "estimate"
        image_cost = estimate_image_cost(image_tokens, model or "")
        return len(screenshots), image_tokens, image_cost, source
    except Exception:
        LOG.debug("Failed to compute image token cost", exc_info=True)
        return len(screenshots), 0, 0.0, None


def _enrich_tree_log_fields(context: SkyvernContext | None, step: Step | None = None) -> dict[str, Any]:
    if context is None:
        return {
            "enrich_tree_mode": EnrichTreeMode.CONTROL.value,
            "enrich_tree_fallback_active": False,
            "enriched_tree_enabled": False,
        }

    retry_index = step.retry_index if step else None
    return {
        "enrich_tree_mode": context.enrich_tree_mode.value,
        "enrich_tree_fallback_active": context.enrich_tree_fallback_active(retry_index=retry_index),
        "enriched_tree_enabled": context.enriched_tree_enabled(),
    }


def _slim_log_fields(context: SkyvernContext | None, prompt_name: str | None) -> dict[str, Any]:
    assigned = context.slim_output_variant_assigned if context else None
    return {
        "prompt_schema_variant": effective_prompt_schema_variant(assigned, prompt_name),
        "prompt_schema_variant_assigned": assigned,
    }


def _hidden_param(response: object, key: str) -> str | None:
    hidden_params = getattr(response, "_hidden_params", None)
    value = hidden_params.get(key) if isinstance(hidden_params, dict) else None
    return value if isinstance(value, str) else None


def _recovered_service_tier(response: object) -> str | None:
    """The tier recovered from the serving deployment when litellm dropped the provider's."""
    return _hidden_param(response, _SERVED_SERVICE_TIER_KEY)


def _service_tier_with_provenance(response: object) -> tuple[str | None, str | None]:
    """The tier to report for a call, and where it came from. Recovered values are recorded
    alongside their provenance, so the two can never be logged apart."""
    recorded_source = _hidden_param(response, _SERVED_SERVICE_TIER_SOURCE_KEY)
    if recorded_source is not None:
        return _recovered_service_tier(response), recorded_source
    reported = getattr(response, "service_tier", None)
    return (reported, _SERVICE_TIER_REPORTED) if isinstance(reported, str) else (None, None)


def _effective_service_tier(response: object) -> str | None:
    """What the provider reported, else what we recovered. Never the other way around."""
    reported = getattr(response, "service_tier", None)
    return reported if isinstance(reported, str) else _recovered_service_tier(response)


# litellm stamps "chatcmpl-<uuid4>" on a response whose provider sent no id; logging it would
# invent a correlation key that matches nothing on the provider side.
_LITELLM_SYNTHESIZED_RESPONSE_ID = re.compile(
    r"chatcmpl-[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
)


def _response_id_log_fields(response: object) -> dict[str, str]:
    response_id = getattr(response, "id", None)
    if not isinstance(response_id, str) or not response_id:
        return {}
    if _LITELLM_SYNTHESIZED_RESPONSE_ID.fullmatch(response_id):
        return {}
    return {"response_id": response_id}


def _api_host_log_fields(response: object) -> dict[str, str]:
    host = urlsplit(_hidden_param(response, "api_base") or "").hostname
    return {"api_host": host} if host else {}


def _response_provider(response: object) -> str | None:
    provider = getattr(response, "provider", None)
    if provider is None:
        hidden_params = getattr(response, "_hidden_params", None)
        provider = hidden_params.get("custom_llm_provider") if isinstance(hidden_params, dict) else None
    return provider if isinstance(provider, str) else None


def _response_finish_reason(response: object) -> str | None:
    # The raw Anthropic SDK reports a stop_reason; map it to litellm's vocabulary so every path logs the same values.
    if isinstance(response, AnthropicMessage):
        return map_finish_reason(response.stop_reason) if response.stop_reason else None
    if isinstance(response, ModelResponse) and response.choices:
        return response.choices[0].finish_reason
    return None


def _halved_reasoning_budget_parameters(active_parameters: dict[str, Any]) -> dict[str, Any] | None:
    """A copy of these parameters with the declared reasoning budget halved.

    None when the request declares no budget, and so has nothing it can hand back to the answer.
    """
    extra_body = active_parameters.get("extra_body")
    if not isinstance(extra_body, dict):
        return None
    reasoning = extra_body.get("reasoning")
    if not isinstance(reasoning, dict):
        return None
    budget = reasoning.get("max_tokens")
    if not isinstance(budget, int) or isinstance(budget, bool) or budget < 2:
        return None
    return {
        **active_parameters,
        "extra_body": {**extra_body, "reasoning": {**reasoning, "max_tokens": budget // 2}},
    }


def _usage_int_field(value: Any, *field_names: str) -> int | None:
    for field_name in field_names:
        field = value.get(field_name) if isinstance(value, dict) else getattr(value, field_name, None)
        if isinstance(field, int) and not isinstance(field, bool):
            return field
    return None


def _cache_creation_tokens(usage: Any) -> int | None:
    if usage is None:
        return None
    details = getattr(usage, "prompt_tokens_details", None) or getattr(usage, "input_tokens_details", None)
    tokens = (
        _usage_int_field(details, "cache_write_tokens", "cache_creation_input_tokens") if details is not None else None
    )
    if tokens is None and details is not None:
        model_extra = getattr(details, "model_extra", None)
        if isinstance(model_extra, dict):
            tokens = _usage_int_field(model_extra, "cache_write_tokens")
    if tokens is None:
        tokens = _usage_int_field(usage, "cache_creation_input_tokens", "cache_write_input_tokens")
    return tokens


def _ember_model_usage_event(
    response: object,
    *,
    request_model: str,
    provider_name: str | None,
    cost: float | None,
    prompt_name: str | None,
) -> ModelUsageEvent:
    try:
        response_model = getattr(response, "model", None)
    except Exception:
        response_model = None
    try:
        usage = getattr(response, "usage", None)
        input_tokens = _usage_int_field(usage, "prompt_tokens", "input_tokens") if usage is not None else None
        output_tokens = _usage_int_field(usage, "completion_tokens", "output_tokens") if usage is not None else None
        details = None
        if usage is not None:
            details = getattr(usage, "prompt_tokens_details", None) or getattr(usage, "input_tokens_details", None)
        cache_read_tokens = _usage_int_field(details, "cached_tokens") if details is not None else None
        if cache_read_tokens is None and usage is not None:
            cache_read_tokens = _usage_int_field(usage, "cache_read_input_tokens")
        cache_creation_tokens = _cache_creation_tokens(usage)
    except Exception:
        input_tokens = None
        output_tokens = None
        cache_read_tokens = None
        cache_creation_tokens = None
    hidden_params = getattr(response, "_hidden_params", None)
    return ModelUsageEvent(
        request_model=request_model,
        response_model=response_model if isinstance(response_model, str) else None,
        provider_name=provider_name,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cache_read_tokens=cache_read_tokens,
        cache_creation_tokens=cache_creation_tokens,
        cost=cost,
        cost_source=(
            "provider_reported"
            if isinstance(hidden_params, dict)
            and hidden_params.get("custom_llm_provider") == "openrouter"
            and LLMAPIHandlerFactory._extract_reported_usage_cost(response) is not None
            else "litellm_estimate"
        )
        if cost is not None
        else None,
        prompt_name=prompt_name,
    )


def _emit_ember_model_usage_for_response(
    response: object,
    *,
    request_model: str,
    prompt_name: str | None,
    cost: float | None,
) -> None:
    try:
        provider_name = _response_provider(response)
        _emit_direct_ember_model_usage(
            _ember_model_usage_event(
                response,
                request_model=request_model,
                provider_name=provider_name,
                cost=cost,
                prompt_name=prompt_name,
            ),
            logger=LOG,
        )
    except Exception:
        try:
            LOG.warning("Failed to emit model usage", exc_info=True)
        except Exception:
            pass


@runtime_checkable
class RouterWithModelList(Protocol):
    model_list: list[dict[str, Any]]


def _get_primary_model_dict(router: Any, main_model_group: str) -> dict[str, Any] | None:
    if isinstance(router, RouterWithModelList):
        for model_dict in router.model_list:
            if model_dict.get("model_name") == main_model_group:
                return model_dict
    return None


def _primary_deployment_label(primary_model_dict: dict[str, Any] | None) -> str | None:
    """Provider label of the primary deployment (e.g. `vertex_ai/gemini-3-flash-preview` -> `gemini-3-flash-preview`)."""
    if not primary_model_dict:
        return None
    litellm_params = primary_model_dict.get("litellm_params") or {}
    model = litellm_params.get("model") if isinstance(litellm_params, dict) else None
    if not isinstance(model, str) or not model:
        return None
    return model.split("/", 1)[-1]


def _inject_gemini_safety_settings(model_list: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Attach safety_settings to Gemini deployments only, in place.

    Setting it as a request-level param instead rides along to whichever deployment the
    router selects, so a non-Gemini fallback (e.g. Azure) 400s on the unknown `safety_settings`
    param and the fallback hop dies. Per-deployment keeps it off the fallback. SKY-11766.
    """
    for deployment in model_list:
        litellm_params = deployment.get("litellm_params") or {}
        if "gemini" in str(litellm_params.get("model", "")).lower():
            litellm_params.setdefault("safety_settings", GEMINI_SAFETY_SETTINGS)
            deployment["litellm_params"] = litellm_params
    return model_list


class LLMCallStats(BaseModel):
    input_tokens: int | None = None
    output_tokens: int | None = None
    reasoning_tokens: int | None = None
    cached_tokens: int | None = None
    llm_cost: float | None = None
    llm_cost_available: bool = False


_Number = TypeVar("_Number", int, float)


def _add_optional(a: _Number | None, b: _Number | None) -> _Number | None:
    return b if a is None else a if b is None else a + b


def _combined_call_stats(first: LLMCallStats, second: LLMCallStats) -> LLMCallStats:
    return LLMCallStats(
        input_tokens=_add_optional(first.input_tokens, second.input_tokens),
        output_tokens=_add_optional(first.output_tokens, second.output_tokens),
        reasoning_tokens=_add_optional(first.reasoning_tokens, second.reasoning_tokens),
        cached_tokens=_add_optional(first.cached_tokens, second.cached_tokens),
        llm_cost=_add_optional(first.llm_cost, second.llm_cost),
        llm_cost_available=first.llm_cost_available and second.llm_cost_available,
    )


def _get_artifact_targets_and_persist_flag(
    step: Step | None,
    is_speculative_step: bool,
    task_v2: TaskV2 | None,
    thought: Thought | None,
    ai_suggestion: AISuggestion | None,
) -> tuple[bool, dict[str, Any]]:
    artifact_targets = {
        "step": step if not is_speculative_step else None,
        "task_v2": task_v2,
        "thought": thought,
        "ai_suggestion": ai_suggestion,
    }
    has_artifact_target = any(value is not None for value in artifact_targets.values())
    should_persist_llm_artifacts = not is_speculative_step and has_artifact_target
    return should_persist_llm_artifacts, artifact_targets


async def _log_hashed_href_map_artifacts_if_needed(
    artifacts: list[BulkArtifactCreationRequest | None],
    context: SkyvernContext | None,
    step: Step | None,
    task_v2: TaskV2 | None,
    thought: Thought | None,
    ai_suggestion: AISuggestion | None,
    *,
    is_speculative_step: bool,
) -> None:
    should_persist_llm_artifacts, artifact_targets = _get_artifact_targets_and_persist_flag(
        step, is_speculative_step, task_v2, thought, ai_suggestion
    )
    if context and context.hashed_href_map and should_persist_llm_artifacts:
        artifacts.append(
            await app.ARTIFACT_MANAGER.prepare_llm_artifact(
                data=json.dumps(context.hashed_href_map, indent=2).encode("utf-8"),
                artifact_type=ArtifactType.HASHED_HREF_MAP,
                **artifact_targets,
            )
        )


def _log_vertex_cache_hit_if_needed(
    context: SkyvernContext | None,
    prompt_name: str,
    llm_identifier: str,
    cached_tokens: int,
) -> None:
    if cached_tokens > 0 and prompt_name == EXTRACT_ACTION_PROMPT_NAME and context and context.vertex_cache_name:
        LOG.info(
            "Vertex cache hit",
            prompt_name=prompt_name,
            llm_key=llm_identifier,
            cached_tokens=cached_tokens,
            cache_name=context.vertex_cache_name,
            cache_key=context.vertex_cache_key,
            cache_variant=context.vertex_cache_variant,
        )


def _normalize_llm_model(model: str | None) -> str | None:
    # LiteLLM's response.model can include a provider prefix
    # (e.g. "vertex_ai/gemini-3-flash-preview", "openai/gpt-4.1-mini") while
    # config-side fallbacks tend to use the bare model name. Strip the
    # prefix so downstream cost aggregation buckets the same model once.
    if not model:
        return model
    return model.split("/")[-1]


def _assert_step_thought_block_exclusive(
    step: Step | None,
    thought: Thought | None,
    workflow_run_block_id: str | None,
) -> None:
    # Each LLM call writes cost to exactly one of: steps.step_cost,
    # observer_thoughts.thought_cost, workflow_run_blocks.llm_cost.
    # Both the run-level SUM and the downstream per-org cost rollups rely on
    # this exclusivity to avoid double-counting.
    set_count = sum(1 for x in (step, thought, workflow_run_block_id) if x is not None)
    if set_count > 1:
        raise ValueError(
            "LLM API handler invoked with more than one of step / thought / workflow_run_block_id set — "
            "these are mutually exclusive"
        )


async def _persist_block_llm_cost(
    workflow_run_block_id: str,
    organization_id: str | None,
    context: skyvern_context.SkyvernContext | None,
    llm_cost: float,
    prompt_name: str | None,
) -> None:
    """Increment workflow_run_blocks.llm_cost or warn if no org_id resolves."""
    block_org_id = organization_id or (context.organization_id if context else None)
    if block_org_id:
        await app.DATABASE.observer.increment_workflow_run_block_llm_cost(
            workflow_run_block_id=workflow_run_block_id,
            organization_id=block_org_id,
            amount=llm_cost,
        )
    else:
        LOG.warning(
            "Block LLM cost dropped: workflow_run_block_id set but no organization_id resolved",
            workflow_run_block_id=workflow_run_block_id,
            llm_cost=llm_cost,
            prompt_name=prompt_name,
        )


def _convert_allowed_fails_policy(policy: LLMAllowedFailsPolicy | None) -> AllowedFailsPolicy | None:
    if policy is None:
        return None

    return AllowedFailsPolicy(
        BadRequestErrorAllowedFails=policy.bad_request_error_allowed_fails,
        AuthenticationErrorAllowedFails=policy.authentication_error_allowed_fails,
        TimeoutErrorAllowedFails=policy.timeout_error_allowed_fails,
        RateLimitErrorAllowedFails=policy.rate_limit_error_allowed_fails,
        ContentPolicyViolationErrorAllowedFails=policy.content_policy_violation_error_allowed_fails,
        InternalServerErrorAllowedFails=policy.internal_server_error_allowed_fails,
    )


# Public so callers (e.g. scripts/skyvern_run_script_helper.get_gemini_3_reasoning_effort_override)
# can validate against the same set instead of duplicating the values.
VALID_GEMINI_3_REASONING_EFFORTS: tuple[str, ...] = ("minimal", "low", "medium", "high")

# A run's LLM experiment settings. A worker running several activities in one process shares the factory, so each run
# keeps its own values in its context rather than on the class.
_THINKING_BUDGET_SETTINGS: ContextVar[dict[str, int] | None] = ContextVar("llm_thinking_budget_settings", default=None)
_PROMPT_CACHING_SETTINGS: ContextVar[dict[str, bool] | None] = ContextVar("llm_prompt_caching_settings", default=None)
# When set, Gemini 3.x calls use `reasoning_effort=<value>` (mapping to `thinkingLevel` in Vertex) instead of the legacy
# `thinking={budget_tokens:N}` payload, which litellm silently drops for Gemini 3 (SKY-9785).
_GEMINI_3_REASONING_EFFORT_OVERRIDE: ContextVar[str | None] = ContextVar(
    "llm_gemini_3_reasoning_effort_override", default=None
)


def _build_litellm_router(llm_config: LLMRouterConfig) -> litellm.Router:
    """Build a litellm.Router from a router config.

    Shared by get_llm_api_handler_with_router (step engine) and LLMCaller (v3 / direct-call
    engines) so both dispatch router/fallback groups identically. Behavior-identical to the
    original inline construction.
    """
    cache_kwargs: dict[str, int | bool] = {}
    if llm_config.redis_max_connections is not None:
        cache_kwargs["max_connections"] = llm_config.redis_max_connections
    if llm_config.redis_ssl:
        cache_kwargs["ssl"] = True

    fallback_groups: list[str]
    if not llm_config.fallback_model_group:
        fallback_groups = []
    elif isinstance(llm_config.fallback_model_group, str):
        fallback_groups = [llm_config.fallback_model_group]
    else:
        fallback_groups = list(llm_config.fallback_model_group)

    # Emit one fallbacks entry per non-terminal hop so secondary entry points
    # (e.g. truncation retry that calls router.acompletion(model=fallback_groups[0]))
    # also benefit from the remaining chain. Equivalent to the legacy single-dict
    # shape for the primary entry point. SKY-10200.
    chain = [llm_config.main_model_group, *fallback_groups]
    fallbacks_payload: list[dict[str, list[str]]] = [{chain[i]: chain[i + 1 :]} for i in range(len(chain) - 1)]

    router = litellm.Router(
        model_list=_inject_gemini_safety_settings([dataclasses.asdict(model) for model in llm_config.model_list]),
        redis_host=llm_config.redis_host,
        redis_port=llm_config.redis_port,
        redis_password=llm_config.redis_password,
        cache_kwargs=cache_kwargs,
        routing_strategy=llm_config.routing_strategy,
        fallbacks=fallbacks_payload,
        # Router-level default timeout. Per litellm router precedence
        # (litellm/router.py:_get_non_stream_timeout) this is the fallback used when neither the
        # caller kwarg nor the per-deployment litellm_params['timeout'] is set. Callers that omit a
        # per-call timeout let per-deployment timeouts apply.
        timeout=settings.LLM_CONFIG_TIMEOUT,
        num_retries=llm_config.num_retries,
        retry_after=llm_config.retry_delay_seconds,
        disable_cooldowns=llm_config.disable_cooldowns,
        allowed_fails=llm_config.allowed_fails,
        allowed_fails_policy=_convert_allowed_fails_policy(llm_config.allowed_fails_policy),
        cooldown_time=llm_config.cooldown_time,
        set_verbose=(False if settings.is_cloud_environment() else llm_config.set_verbose),
        enable_pre_call_checks=True,
    )
    if llm_config.redis_host:
        # Provider exceptions can echo customer input. Keep cooldown timing and status shared.
        router.cooldown_cache.exception_masker.visible_prefix = 0
        router.cooldown_cache.exception_masker.visible_suffix = 0
    # LiteLLM's Deployment validation removes str subclasses. Keep source identities
    # on the router that owns these deployments, including across cached-config changes.
    router._skyvern_model_group_provenance = MappingProxyType(
        {
            str(model.model_name): model.model_name
            for model in llm_config.model_list
            if is_generated_log_field("model_name", model.model_name)
        }
    )
    return router


# Cache routers by llm_key so concurrent LLMCaller instances (v3 builds one per run) share a single
# litellm.Router + redis pool instead of rebuilding per task. NOTE: this is a SEPARATE cache from
# LLMAPIHandlerFactory._router_handler_cache (which caches step-engine *handlers*), so a router group
# used by both the step engine and LLMCaller currently has two Router instances (two redis pools,
# independent cooldown state). Accepted at current v3 volume; unifying the two is a follow-up.
_LLMCALLER_ROUTER_CACHE: dict[str, litellm.Router] = {}
# The config each cached router was built from: a config replaced after the router was cached (for example by a
# registry config transform) gets a new router instead of the stale one.
_LLMCALLER_ROUTER_CONFIGS: dict[str, LLMRouterConfig] = {}


def _get_or_build_cached_router(llm_key: str, llm_config: LLMRouterConfig) -> litellm.Router:
    cached = _LLMCALLER_ROUTER_CACHE.get(llm_key)
    if cached is None or _LLMCALLER_ROUTER_CONFIGS.get(llm_key) is not llm_config:
        cached = _build_litellm_router(llm_config)
        _LLMCALLER_ROUTER_CACHE[llm_key] = cached
        _LLMCALLER_ROUTER_CONFIGS[llm_key] = llm_config
    return cached


class LLMAPIHandlerFactory:
    _custom_handlers: dict[str, LLMAPIHandler] = {}
    _handler_cache: dict[str, tuple[LLMConfig, LLMAPIHandler]] = {}
    _router_handler_cache: dict[str, LLMAPIHandler] = {}
    # Config each cached router handler was built from; see _LLMCALLER_ROUTER_CONFIGS.
    _router_handler_configs: dict[str, LLMRouterConfig] = {}

    @staticmethod
    def _strip_static_prompt_from_messages(messages: list[dict[str, Any]], static_prompt: str) -> bool:
        """
        Strips the static prompt from the first matching user message in the list.
        Returns True if the prompt was found and stripped, False otherwise.

        This handles both string content and list-based content (e.g. for vision models).
        The static prompt is right-stripped to handle trailing newlines from templates.
        The remaining dynamic content is left-stripped to handle connector whitespace.
        """
        static_text = static_prompt.rstrip()
        prompt_stripped = False

        for msg in messages:
            if msg.get("role") == "user":
                content = msg.get("content")
                if isinstance(content, str):
                    if content.startswith(static_text):
                        msg["content"] = content[len(static_text) :].lstrip()
                        prompt_stripped = True
                        break
                elif isinstance(content, list):
                    for block in content:
                        if block.get("type") == "text":
                            text = block.get("text", "")
                            if text.startswith(static_text):
                                block["text"] = text[len(static_text) :].lstrip()
                                prompt_stripped = True
                                break
                    if prompt_stripped:
                        break

        return prompt_stripped

    @staticmethod
    def _cache_static_prompt_for_anthropic(
        messages: list[dict[str, Any]], static_prompt: str, task_prompt: str | None = None
    ) -> bool:
        marked_static_block = {
            "type": "text",
            "text": static_prompt.rstrip(),
            "cache_control": {"type": "ephemeral"},
        }
        for message in messages:
            if message.get("role") != "user":
                continue
            content = message.get("content")
            if not isinstance(content, list):
                return False
            if not (content and content[0] == marked_static_block):
                if not LLMAPIHandlerFactory._strip_static_prompt_from_messages([message], static_prompt):
                    return False
                content.insert(0, marked_static_block)
            if task_prompt and len(content) > 1:
                LLMAPIHandlerFactory._mark_cached_prefix(
                    content, 1, task_prompt, {"cache_control": {"type": "ephemeral"}}
                )
            return True
        return False

    @staticmethod
    def _system_message(
        system_prompt: str, prompt_name: str, llm_config: LLMConfig | LLMRouterConfig
    ) -> dict[str, Any]:
        block: dict[str, Any] = {"type": "text", "text": system_prompt}
        if prompt_name in CACHED_SYSTEM_PROMPT_NAMES and uses_only_anthropic_models(llm_config):
            block["cache_control"] = {"type": "ephemeral"}
        return {"role": "system", "content": [block]}

    @staticmethod
    def _mark_prompt_for_openai(
        messages: list[dict[str, Any]], prompt_name: str, static_prompt: str | None, task_prompt: str | None
    ) -> bool:
        mark = {"prompt_cache_breakpoint": {"mode": "explicit"}}
        if prompt_name in CHECK_USER_GOAL_PROMPT_NAMES:
            return LLMAPIHandlerFactory._cache_check_user_goal_prefix(messages, mark)
        if prompt_name != EXTRACT_ACTION_PROMPT_NAME or not static_prompt:
            return False
        content = next((message["content"] for message in messages if message["role"] == "user"), None)
        # The blank line between the two parts stays in the first block, so the blocks join to the exact prompt.
        if not isinstance(content, list) or not LLMAPIHandlerFactory._mark_cached_prefix(
            content, 0, f"{static_prompt.rstrip()}\n\n", mark
        ):
            return False
        if task_prompt:
            LLMAPIHandlerFactory._mark_cached_prefix(content, 1, task_prompt, mark)
        return True

    @staticmethod
    def _cache_check_user_goal_prefix(messages: list[dict[str, Any]], mark: dict[str, Any]) -> bool:
        user_message = next((message for message in messages if message.get("role") == "user"), None)
        content = user_message.get("content") if user_message else None
        if not isinstance(content, list) or not content or content[0].get("type") != "text":
            return False
        text = content[0].get("text", "")
        cut = min((at for at in map(text.find, _CHECK_USER_GOAL_PER_CALL_SECTIONS) if at > 0), default=0)
        return cut > 0 and LLMAPIHandlerFactory._mark_cached_prefix(content, 0, text[:cut], mark)

    @staticmethod
    def _mark_cached_prefix(content: list[dict[str, Any]], index: int, prefix: str, mark: dict[str, Any]) -> bool:
        block = content[index]
        text = block.get("text", "")
        if block.get("type") != "text" or not text.startswith(prefix) or len(text) <= len(prefix):
            return False
        content[index : index + 1] = [
            {"type": "text", "text": prefix, **mark},
            {**block, "text": text[len(prefix) :]},
        ]
        return True

    @staticmethod
    def _models_equivalent(left: str | None, right: str | None) -> bool:
        """Used only by `llm_api_handler_with_router_and_fallback`. Router model
        groups carry the `vertex-` prefix while LiteLLM responses return the
        underlying provider label (e.g. `gemini-3-flash-preview`). Stripping the prefix
        lets us detect whether the configured primary (the router's
        `main_model_group`) actually served the request without replumbing every
        config/registry reference.
        """
        if left == right:
            return True
        if left is None or right is None:
            return False

        def _normalize(label: str) -> str:
            normalized = label.lower()
            return normalized[len("vertex-") :] if normalized.startswith("vertex-") else normalized

        return _normalize(left) == _normalize(right)

    @staticmethod
    def _served_deployment(router: Any, response: Any) -> Any | None:
        """Resolve the litellm deployment that served a router response, or None when
        unavailable (direct litellm.acompletion paths, test doubles)."""
        hidden_params = getattr(response, "_hidden_params", None)
        model_id = hidden_params.get("model_id") if isinstance(hidden_params, dict) else None
        if not model_id:
            return None
        get_deployment = getattr(router, "get_deployment", None)
        if get_deployment is None:
            return None
        # Never let identity resolution fail a completed request — the outer handler
        # would convert a post-success exception into LLMProviderError.
        try:
            return get_deployment(model_id=model_id)
        except Exception as e:
            LOG.info(
                "Failed to resolve serving deployment from model_id",
                sampling=True,
                model_id=model_id,
                error=str(e),
            )
            return None

    @staticmethod
    def _served_model_group(router: Any, response: Any) -> str | None:
        """Resolve the litellm deployment group that served a router response, or None
        when unavailable (direct litellm.acompletion paths, test doubles)."""
        group = getattr(LLMAPIHandlerFactory._served_deployment(router, response), "model_name", None)
        provenance = getattr(router, "_skyvern_model_group_provenance", None)
        if isinstance(group, str) and isinstance(provenance, MappingProxyType):
            return provenance.get(group, group)
        return group

    @staticmethod
    def _deployment_service_tier(deployment: Any) -> str | None:
        """Service tier configured on a router deployment, lower-cased. litellm keeps it as a
        pydantic extra on LiteLLM_Params, so it is absent on deployments that declare none.
        Returned normalised because litellm lower-cases before selecting a price key while our
        own long-context correction compares exactly, and the two must not disagree."""
        get = getattr(getattr(deployment, "litellm_params", None), "get", None)
        if get is None:
            return None
        tier = get("service_tier")
        if not isinstance(tier, str) or tier.lower() not in _PRICEABLE_SERVICE_TIERS:
            return None
        return tier.lower()

    @staticmethod
    def _served_service_tier(router: Any, response: Any) -> tuple[str | None, str | None]:
        """The tier a router response was served on, paired with where that answer came from.

        What the provider reported always wins — including when it disagrees with the leg we
        dispatched on, because a downgrade we overwrote would be a real billing event hidden.
        Only in its absence do we fall back to the tier configured on the deployment that
        served the call. That fallback identifies the leg rather than the request: flex and
        standard are separate deployments and a refused flex request 429s onto the fallback
        one. It assumes the provider never accepts a flex request and quietly serves it at
        standard, which is measured but not guaranteed — hence the provenance in the return.

        A deployment that declares no priceable tier yields provenance ``None``, not
        "inferred": no tier was requested, so none was lost and nothing was inferred. Most
        router traffic is that shape, and labelling it would drown the values that mean
        something.
        """
        reported = getattr(response, "service_tier", None)
        if isinstance(reported, str):
            return reported, _SERVICE_TIER_REPORTED
        deployment = LLMAPIHandlerFactory._served_deployment(router, response)
        if deployment is None:
            return None, _SERVICE_TIER_UNRESOLVED
        tier = LLMAPIHandlerFactory._deployment_service_tier(deployment)
        return (tier, _SERVICE_TIER_INFERRED) if tier is not None else (None, None)

    @staticmethod
    def _record_served_service_tier(router: Any, response: Any) -> tuple[str | None, str | None]:
        """Put back the service tier litellm drops when it bridges a call to /v1/responses.

        OpenAI rejects tools + reasoning_effort on /v1/chat/completions for gpt-5.6, so litellm
        transparently re-routes through /v1/responses; its response translation
        (litellm 1.89.1, completion_extras/litellm_responses_transformation/transformation.py,
        transform_response) copies choices/model/usage/_hidden_params and drops service_tier.
        completion_cost then misses the *_flex price keys and bills flex traffic at the standard
        rate — a 2x over-report. Delete this once a litellm release carries the field through.

        Records only what the provider did not report, and records it beside the response rather
        than on it, so neither the persisted artifact nor a later reader can mistake a value we
        derived for one the provider sent.
        """
        try:
            tier, source = LLMAPIHandlerFactory._served_service_tier(router, response)
        except Exception as e:
            # The outer handler turns any raise here into LLMProviderError, failing a request the
            # provider has already billed us for.
            LOG.info("Failed to resolve the served service tier", error=str(e))
            return None, None
        if source is None or source == _SERVICE_TIER_REPORTED:
            return tier, source
        if source == _SERVICE_TIER_UNRESOLVED:
            LOG.info(
                "Router response carried no service tier and no resolvable deployment",
                sampling=True,
                model=getattr(response, "model", None),
            )
        hidden_params = getattr(response, "_hidden_params", None)
        if isinstance(hidden_params, dict):
            hidden_params[_SERVED_SERVICE_TIER_SOURCE_KEY] = source
            if tier is not None:
                hidden_params[_SERVED_SERVICE_TIER_KEY] = tier
        return tier, source

    @staticmethod
    def _extract_token_counts(response: ModelResponse | CustomStreamWrapper) -> tuple[int, int, int, int]:
        """Extract token counts from response usage information."""
        input_tokens = 0
        output_tokens = 0
        reasoning_tokens = 0
        cached_tokens = 0

        if hasattr(response, "usage") and response.usage:
            input_tokens = getattr(response.usage, "prompt_tokens", 0)
            output_tokens = getattr(response.usage, "completion_tokens", 0)

            # Extract reasoning tokens from completion_tokens_details
            completion_token_detail = getattr(response.usage, "completion_tokens_details", None)
            if completion_token_detail:
                reasoning_tokens = getattr(completion_token_detail, "reasoning_tokens", 0) or 0

            # Extract cached tokens from prompt_tokens_details
            cached_token_detail = getattr(response.usage, "prompt_tokens_details", None)
            if cached_token_detail:
                cached_tokens = getattr(cached_token_detail, "cached_tokens", 0) or 0

            # Fallback: Some providers expose cache_read_input_tokens directly on usage
            if cached_tokens == 0:
                cached_tokens = getattr(response.usage, "cache_read_input_tokens", 0) or 0

        return input_tokens, output_tokens, reasoning_tokens, cached_tokens

    @staticmethod
    def _extract_reported_usage_cost(response: object) -> float | None:
        """Return provider-reported cost from response.usage.cost when present."""
        usage = getattr(response, "usage", None)
        if not usage:
            return None

        cost = getattr(usage, "cost", None)
        if cost is None and isinstance(usage, dict):
            cost = usage.get("cost")
        if cost is None:
            return None

        try:
            cost_value = float(cost)
        except (TypeError, ValueError):
            return None

        return cost_value if cost_value >= 0 else None

    @staticmethod
    def _openrouter_model_name(llm_key: str, llm_config: LLMConfig | LLMRouterConfig) -> str | None:
        """Return the OpenRouter model id when the handler routes through OpenRouter."""
        if llm_key.startswith("openrouter/"):
            return llm_key
        if isinstance(llm_config, LLMConfig) and llm_config.model_name.startswith("openrouter/"):
            return llm_config.model_name
        return None

    @staticmethod
    def _get_cost_model_override(requested_model: str | None) -> tuple[str, str] | None:
        # Bedrock returns the bare Claude name, which otherwise selects direct Anthropic prices.
        if requested_model in {
            "bedrock/us.anthropic.claude-opus-5-5",
            "bedrock/us.anthropic.claude-haiku-5-5",
            "bedrock/us.anthropic.claude-opus-5-6",
        }:
            return requested_model, "bedrock"
        return None

    @staticmethod
    def billed_cost_or_none(response: ModelResponse | CustomStreamWrapper) -> float | None:
        """OpenRouter's billed usage.cost for an OpenRouter-served response, else the litellm cost.

        The billed amount already reflects the served tier and cache-write charges, and needs no
        price table for models litellm cannot price.
        """
        hidden_params = getattr(response, "_hidden_params", None)
        if isinstance(hidden_params, dict) and hidden_params.get("custom_llm_provider") == "openrouter":
            reported_cost = LLMAPIHandlerFactory._extract_reported_usage_cost(response)
            if reported_cost is not None:
                return reported_cost
        return LLMAPIHandlerFactory.completion_cost_or_none(response)

    @staticmethod
    def completion_cost_or_none(response: ModelResponse | CustomStreamWrapper) -> float | None:
        """Correct LiteLLM tier and model-resolution gaps for internal cost tracking."""
        # litellm resolves an explicit service_tier kwarg ahead of the response attribute, so a
        # tier recovered out of band selects the *_flex price keys without us pricing anything
        # ourselves. Passed only when recovered, leaving the reported-tier path on litellm's own
        # resolution rather than routing every call through our short-circuit.
        pricing: dict[str, Any] = {}
        if (recovered_tier := _recovered_service_tier(response)) is not None:
            pricing["service_tier"] = recovered_tier
        pricing.update(regional_pricing(_response_provider(response), _hidden_param(response, "api_base")))
        hidden_params = getattr(response, "_hidden_params", None)
        requested_model = hidden_params.get("litellm_model_name", "") if isinstance(hidden_params, dict) else ""
        try:
            if cost_model_override := LLMAPIHandlerFactory._get_cost_model_override(requested_model):
                model, provider = cost_model_override
                cost = litellm.completion_cost(
                    completion_response=response, base_model=model, custom_llm_provider=provider
                )
            else:
                cost = litellm.completion_cost(completion_response=response, **pricing)
        except Exception as e:
            LOG.debug("Failed to calculate LLM cost", error=str(e), exc_info=True)
            return None
        provider_specific = hidden_params.get("provider_specific_fields") if isinstance(hidden_params, dict) else None
        if isinstance(provider_specific, dict) and provider_specific.get("traffic_type") == _VERTEX_FLEX_TRAFFIC_TYPE:
            return cost * _VERTEX_FLEX_COST_MULTIPLIER
        if LLMAPIHandlerFactory._is_openai_direct_gpt5_6_long_context_flex(response, hidden_params):
            return cost * _OPENAI_GPT5_6_FLEX_LONG_CONTEXT_MULTIPLIER
        usage = getattr(response, "usage", None)
        prompt_tokens = getattr(usage, "prompt_tokens", 0) if usage else 0
        model_name = requested_model if isinstance(requested_model, str) else None
        return cost * long_prompt_cost_multiplier(model_name, prompt_tokens)

    @staticmethod
    def _is_openai_direct_gpt5_6_long_context_flex(
        response: ModelResponse | CustomStreamWrapper, hidden_params: object
    ) -> bool:
        if _effective_service_tier(response) != "flex":
            return False
        # litellm_model_name keeps the pre-request model string (unlike response.model,
        # which litellm strips to the bare provider label), so "azure/" still excludes Azure.
        requested_model = hidden_params.get("litellm_model_name") if isinstance(hidden_params, dict) else None
        if not isinstance(requested_model, str):
            return False
        direct_model = requested_model.removeprefix("openai/").removeprefix("responses/")
        if not direct_model.startswith((_OPENAI_GPT5_6_MODEL_PREFIX, *_OPENAI_GPT6_MODEL_PREFIXES)):
            return False
        usage = getattr(response, "usage", None)
        prompt_tokens = getattr(usage, "prompt_tokens", 0) if usage else 0
        return bool(prompt_tokens and prompt_tokens > _OPENAI_GPT5_6_LONG_CONTEXT_THRESHOLD)

    @staticmethod
    def _apply_thinking_budget_optimization(
        parameters: dict[str, Any], new_budget: int, llm_config: LLMConfig | LLMRouterConfig, prompt_name: str
    ) -> None:
        """Apply thinking budget optimization based on model type and LiteLLM reasoning support."""
        # Compute a safe model label and a representative model for capability checks
        model_label = LLMAPIHandlerFactory._get_model_label(llm_config)
        check_model = LLMAPIHandlerFactory._get_check_model(llm_config, model_label)

        # Check reasoning support (safe call - log but don't fail if litellm errors)
        supports_reasoning = False
        if check_model:
            try:
                supports_reasoning = litellm.supports_reasoning(model=check_model)
            except Exception as exc:  # pragma: no cover - diagnostic safeguard
                LOG.debug(
                    "Failed to check reasoning support via litellm",
                    model=check_model,
                    error=str(exc),
                )

        try:
            # Gemini router/fallback configs (e.g., gemini-3-pro-gpt-5-fallback-router)
            # are not recognized by litellm, but they do support reasoning budgets.
            if not supports_reasoning and model_label:
                model_label_lower = model_label.lower()
                if "gemini" in model_label_lower and "fallback" in model_label_lower:
                    supports_reasoning = True
                    LOG.debug(
                        "Forcing reasoning support for Gemini fallback model",
                        prompt_name=prompt_name,
                        budget=new_budget,
                        model=model_label,
                    )

            if check_model and not supports_reasoning:
                LOG.debug(
                    "Thinking budget optimization not supported for model",
                    prompt_name=prompt_name,
                    budget=new_budget,
                    model=model_label,
                )
                return
            # Apply optimization based on model type
            model_label_lower = (model_label or "").lower()
            if "gemini" in model_label_lower:
                # Gemini models use the exact integer budget value
                LLMAPIHandlerFactory._apply_gemini_thinking_optimization(
                    parameters, new_budget, llm_config, prompt_name
                )
            elif "anthropic" in model_label_lower or "claude" in model_label_lower:
                # Anthropic/Claude models use "low" for all budget values (per LiteLLM constants)
                LLMAPIHandlerFactory._apply_anthropic_thinking_optimization(
                    parameters, new_budget, llm_config, prompt_name
                )
            elif llm_config.pin_reasoning_effort:
                LLMAPIHandlerFactory._apply_pinned_parameters(parameters, llm_config)
                LOG.debug(
                    "Thinking budget optimization left reasoning_effort pinned by config",
                    prompt_name=prompt_name,
                    budget=new_budget,
                    model=model_label,
                    reasoning_effort=parameters.get("reasoning_effort"),
                )
                return
            else:
                is_xai_model = (check_model or "").lower().startswith("xai/")
                reasoning_effort = (parameters.get("reasoning_effort") or "low") if is_xai_model else "low"
                parameters["reasoning_effort"] = reasoning_effort
                LOG.debug(
                    "Applied thinking budget optimization (reasoning_effort)",
                    prompt_name=prompt_name,
                    budget=new_budget,
                    reasoning_effort=reasoning_effort,
                    model=model_label,
                )
        except (AttributeError, KeyError, TypeError) as e:
            LOG.warning(
                "Failed to apply thinking budget optimization",
                prompt_name=prompt_name,
                budget=new_budget,
                model=model_label,
                error=str(e),
                exc_info=True,
            )

    # Anthropic API requires budget_tokens >= 1024
    ANTHROPIC_MIN_THINKING_BUDGET = 1024
    ADAPTIVE_THINKING_EFFORT = "low"

    @staticmethod
    def requires_adaptive_thinking(model_name: str | None) -> bool:
        # These models reject manual thinking budgets. LiteLLM 1.89.1 also passes
        # adaptive thinking through for the Bedrock Opus 5.5 deployment.
        return model_name in {
            "anthropic/claude-opus-4-7",
            "anthropic/claude-opus-4-8",
            "anthropic/claude-fable-5",
            "anthropic/claude-fable-5-1",
            "anthropic/claude-fable-5-2",
            "anthropic/claude-opus-5",
            "anthropic/claude-opus-5-5",
            "bedrock/us.anthropic.claude-opus-5-5",
            "anthropic/claude-sonnet-5-5",
            "bedrock/global.anthropic.claude-sonnet-5-5",
            "anthropic/claude-haiku-5-5",
            "bedrock/us.anthropic.claude-haiku-5-5",
            "anthropic/claude-opus-5-6",
            "bedrock/us.anthropic.claude-opus-5-6",
            "anthropic/claude-sonnet-5-6",
            "bedrock/global.anthropic.claude-sonnet-5-6",
            "anthropic-claude-opus-4-8",
            "anthropic-claude-fable-5",
            "anthropic-claude-fable-5-1",
            "anthropic-claude-opus-5",
            "anthropic-claude-opus-5-5",
            "anthropic-claude-sonnet-5-5",
        }

    @staticmethod
    def _apply_anthropic_thinking_optimization(
        parameters: dict[str, Any], new_budget: int, llm_config: LLMConfig | LLMRouterConfig, prompt_name: str
    ) -> None:
        """Apply thinking optimization for Anthropic/Claude models."""
        model_label = LLMAPIHandlerFactory._get_model_label(llm_config)
        check_model = LLMAPIHandlerFactory._get_check_model(llm_config, model_label)

        if LLMAPIHandlerFactory.requires_adaptive_thinking(check_model):
            effort = (
                llm_config.reasoning_effort
                if llm_config.pin_reasoning_effort and llm_config.reasoning_effort
                else LLMAPIHandlerFactory.ADAPTIVE_THINKING_EFFORT
            )
            parameters["thinking"] = {"type": "adaptive"}
            parameters.setdefault("output_config", {})["effort"] = effort
            LOG.debug(
                "Applied thinking budget optimization (adaptive)",
                prompt_name=prompt_name,
                effort=effort,
                model=model_label,
            )
            return

        if llm_config.reasoning_effort is not None:
            # Use reasoning_effort if configured in LLM config - always use "low" per LiteLLM constants
            parameters["reasoning_effort"] = "low"
            # Get safe model label for logging
            model_label = getattr(llm_config, "model_name", None)
            if model_label is None and isinstance(llm_config, LLMRouterConfig):
                model_label = getattr(llm_config, "main_model_group", "router")

            LOG.debug(
                "Applied thinking budget optimization (reasoning_effort)",
                prompt_name=prompt_name,
                budget=new_budget,
                reasoning_effort="low",
                model=model_label,
            )
        else:
            # Use thinking parameter with budget_tokens for Anthropic models.
            # Anthropic API requires budget_tokens >= 1024.
            clamped_budget = max(new_budget, LLMAPIHandlerFactory.ANTHROPIC_MIN_THINKING_BUDGET)
            if "thinking" in parameters and isinstance(parameters["thinking"], dict):
                parameters["thinking"]["budget_tokens"] = clamped_budget
            else:
                parameters["thinking"] = {"budget_tokens": clamped_budget, "type": "enabled"}
            # Get safe model label for logging
            model_label = getattr(llm_config, "model_name", None)
            if model_label is None and isinstance(llm_config, LLMRouterConfig):
                model_label = getattr(llm_config, "main_model_group", "router")

            LOG.debug(
                "Applied thinking budget optimization (thinking)",
                prompt_name=prompt_name,
                budget=clamped_budget,
                model=model_label,
            )

    @staticmethod
    def _custom_llm_owns_thinking(llm_key: str, parameters: dict[str, Any]) -> bool:
        """Whether a custom LLM supplied its own thinking payload via extra_parameters.

        When it did, the platform's default thinking-budget optimization must be skipped so it
        neither overwrites the customer budget nor in-place mutates the shared config dict. SKY-13345.
        """
        return is_custom_llm_key(llm_key) and ("thinking" in parameters or "thinking_level" in parameters)

    @staticmethod
    def _is_gemini_3_model(llm_config: LLMConfig | LLMRouterConfig) -> bool:
        """Detect whether the underlying provider is Gemini 3.x.

        Routers carry their primary as `main_model_group` (e.g.
        `vertex-gemini-3-flash-preview`) while the top-level `model_name`
        is the router alias (e.g. `gemini-3.0-flash-gpt-5-fallback-router`).
        Both contain the `gemini-3` substring, so a single check on either
        identifies the case where Vertex rejects `thinkingBudget` semantics.
        """
        if isinstance(llm_config, LLMRouterConfig):
            main_group = getattr(llm_config, "main_model_group", "") or ""
            if "gemini-3" in main_group.lower():
                return True
        model_name = getattr(llm_config, "model_name", "") or ""
        return "gemini-3" in model_name.lower()

    @staticmethod
    def _apply_gemini_thinking_optimization(
        parameters: dict[str, Any], new_budget: int, llm_config: LLMConfig | LLMRouterConfig, prompt_name: str
    ) -> None:
        """Apply thinking optimization for Gemini models using exact integer budget value."""
        model_label = LLMAPIHandlerFactory._get_model_label(llm_config)

        # Gemini 3 experiment (SKY-9785): override runs BEFORE the thinking_level
        # early-return guard below — the single-handler path (api_handler_factory.py
        # ~1402) merges `llm_config.litellm_params` into `parameters` before this
        # function runs, which lifts `thinking_level="minimal"` from Gemini 3 configs
        # into `parameters`. Without this ordering, the guard would fire and the
        # override would silently skip direct Gemini 3 configs (task/workflow-level
        # model overrides that bypass the router).
        override = _GEMINI_3_REASONING_EFFORT_OVERRIDE.get()
        if override and LLMAPIHandlerFactory._is_gemini_3_model(llm_config):
            parameters["reasoning_effort"] = override
            # litellm raises 400 if both reasoning_effort and thinking_budget land
            # on the same Gemini 3 request; clear any conflicting payload that may
            # have been merged from the model config or set earlier.
            parameters.pop("thinking", None)
            parameters.pop("thinking_level", None)
            LOG.debug(
                "Applied Gemini 3 thinking_level via reasoning_effort experiment override",
                prompt_name=prompt_name,
                reasoning_effort=override,
                model=model_label,
            )
            return

        # Models that use thinking_level (e.g. Gemini 3 Pro/Flash) don't support budget_tokens.
        # Their reasoning is already bounded by the thinking_level set in their config, so skip.
        # A router whose primary is not Gemini keeps thinking_level on the Gemini deployment, not in `parameters`,
        # and the request-level budget would reach that deployment and be rejected by litellm.
        if "thinking_level" in parameters or (
            isinstance(llm_config, LLMRouterConfig)
            and any(
                "thinking_level" in deployment.litellm_params for deployment in _dispatchable_deployments(llm_config)
            )
        ):
            return

        if "thinking" in parameters and isinstance(parameters["thinking"], dict):
            parameters["thinking"]["budget_tokens"] = new_budget
        else:
            thinking_payload: dict[str, Any] = {"budget_tokens": new_budget}
            if settings.GEMINI_INCLUDE_THOUGHT:
                thinking_payload["type"] = "enabled"
            parameters["thinking"] = thinking_payload

        LOG.debug(
            "Applied thinking budget optimization (budget_tokens)",
            prompt_name=prompt_name,
            budget=new_budget,
            model=model_label,
        )

    @staticmethod
    def _get_model_label(llm_config: LLMConfig | LLMRouterConfig) -> str | None:
        """Extract a safe model label from LLMConfig or LLMRouterConfig for logging and capability checks."""
        model_label = getattr(llm_config, "model_name", None)
        # Compute a safe model label and a representative model for capability checks
        if model_label is None and isinstance(llm_config, LLMRouterConfig):
            model_label = getattr(llm_config, "main_model_group", "router")
        return model_label

    @staticmethod
    def _get_check_model(llm_config: LLMConfig | LLMRouterConfig, model_label: str | None) -> str | None:
        """Get a representative model name for capability checks from LLMRouterConfig or use the model label."""
        check_model = model_label
        if isinstance(llm_config, LLMRouterConfig) and getattr(llm_config, "model_list", None):
            try:
                primary_model = llm_config.model_list[0]  # type: ignore[attr-defined]
                check_model = primary_model.litellm_params.get("model") or primary_model.model_name or model_label
            except Exception:
                check_model = model_label
        return check_model

    @staticmethod
    def uses_openai_responses_bridge(llm_config: LLMConfig | LLMRouterConfig) -> bool:
        """GPT-5.6 bridges implicitly; GPT-6 opts in via the explicit Responses route."""

        def _is_bridge_model(candidate: Any) -> bool:
            if not isinstance(candidate, str):
                return False
            return candidate.startswith(("openai/responses/", "azure/responses/")) or candidate.rsplit("/", 1)[
                -1
            ].lower().startswith(_OPENAI_GPT5_6_MODEL_PREFIX)

        # litellm decides the bridge from the DISPATCHED model string alone, so this check reads
        # exactly that and nothing else (a model_info label saying gpt-5.6 would answer True where
        # litellm will not bridge, sending the dict to a chat-completions endpoint).
        if isinstance(llm_config, LLMRouterConfig):
            # EVERY deployment that can serve the call must be a bridge model: a mixed router
            # could hand the dict reasoning_effort to a non-bridge fallback, which rejects it.
            deployments = _dispatchable_deployments(llm_config)
            if not deployments:
                return False
            return all(_is_bridge_model(deployment.litellm_params.get("model")) for deployment in deployments)
        return _is_bridge_model(llm_config.model_name)

    @staticmethod
    def is_github_copilot_endpoint() -> bool:
        """Check if the OPENAI_COMPATIBLE endpoint is GitHub Copilot."""
        return (
            settings.OPENAI_COMPATIBLE_API_BASE is not None
            and settings.OPENAI_COMPATIBLE_GITHUB_COPILOT_DOMAIN in settings.OPENAI_COMPATIBLE_API_BASE
        )

    @staticmethod
    def _maybe_get_flex_handler(default: LLMAPIHandler) -> LLMAPIHandler | None:
        """Return a flex-tier handler if context says we should flex-route the given default,
        or None to indicate the caller should use the default handler unchanged.

        Centralizes the flex routing decision so both `get_override_llm_api_handler`
        (override-aware callers) and `wrap_for_flex_routing` (direct-caller protection
        for `app.LLM_API_HANDLER` etc.) consult the same logic and tag the same span.
        """
        ctx = skyvern_context.current()
        if ctx is None or not ctx.use_flex_llm_routing:
            return None
        # Cached handlers carry .llm_key (set in get_llm_api_handler /
        # get_llm_api_handler_with_router). For LLMCaller-backed handlers (openrouter,
        # GitHub Copilot via OPENAI_COMPATIBLE) the returned handler is `llm_caller.call`
        # — a bound method whose .__self__ is the LLMCaller instance carrying .llm_key.
        # Fall back to settings.LLM_KEY for stub handlers (e.g. dummy_llm_api_handler).
        effective_key = (
            getattr(default, "llm_key", None)
            or getattr(getattr(default, "__self__", None), "llm_key", None)
            or settings.LLM_KEY
        )
        flex_key = app.AGENT_FUNCTION.get_flex_llm_key(effective_key)
        # is_registered() check makes the gate a clean no-op on deploys where flex routers
        # weren't registered (e.g. ENABLE_AZURE_GPT5=false). Without it every eligible call
        # would log a warning and pay the cost of an exception just to fall through.
        if not flex_key or not LLMConfigRegistry.is_registered(flex_key):
            return None
        try:
            flex_handler = LLMAPIHandlerFactory.get_llm_api_handler(flex_key)
            # get_current_span() returns a NonRecordingSpan when no span is active;
            # set_attribute is a no-op on that, so no None check needed.
            span = otel_trace.get_current_span()
            span.set_attribute("flex_routing_applied", True)
            span.set_attribute("flex_routing_resolved_key", flex_key)
            return flex_handler
        except Exception:
            LOG.warning(
                "Failed to get flex LLM API handler, falling back to non-flex resolution.",
                flex_key=flex_key,
                effective_key=effective_key,
                exc_info=True,
            )
            return None

    @staticmethod
    def resolve_non_flex_llm_key_for_manual_run(llm_key: str | None) -> str | None:
        """Return a registered non-flex twin for a manual-like run, or None."""
        ctx = skyvern_context.current()
        if ctx is None or not is_manual_like_workflow_run_trigger_type(ctx.trigger_type):
            return None
        non_flex_key = app.AGENT_FUNCTION.get_non_flex_llm_key(llm_key)
        if not non_flex_key or not LLMConfigRegistry.is_registered(non_flex_key):
            return None
        return non_flex_key

    @staticmethod
    def us_only_key_for_run(llm_key: str) -> str:
        """The key of us_only_route, or for a US-only key its flex-free copy when a person started the run."""
        route = us_only_route(llm_key)
        if not LLMConfigRegistry.is_us_only(route):
            return route
        return LLMAPIHandlerFactory.resolve_non_flex_llm_key_for_manual_run(route) or route

    @staticmethod
    def _maybe_get_non_flex_handler(default: LLMAPIHandler) -> LLMAPIHandler | None:
        """Mirror of `_maybe_get_flex_handler` for the inverse direction: swap a flex
        default for its non-flex twin when `trigger_type` is manual-like."""
        effective_key = (
            getattr(default, "llm_key", None)
            or getattr(getattr(default, "__self__", None), "llm_key", None)
            or settings.LLM_KEY
        )
        non_flex_key = LLMAPIHandlerFactory.resolve_non_flex_llm_key_for_manual_run(effective_key)
        if not non_flex_key:
            return None
        try:
            non_flex_handler = LLMAPIHandlerFactory.get_llm_api_handler(non_flex_key)
            span = otel_trace.get_current_span()
            span.set_attribute("non_flex_routing_applied", True)
            span.set_attribute("non_flex_routing_resolved_key", non_flex_key)
            return non_flex_handler
        except Exception:
            LOG.warning(
                "Failed to get non-flex LLM API handler, falling back to default (flex) resolution.",
                non_flex_key=non_flex_key,
                effective_key=effective_key,
                exc_info=True,
            )
            return None

    @staticmethod
    def wrap_for_flex_routing(handler: LLMAPIHandler, *, secondary: bool = False) -> LLMAPIHandler:
        """Wrap a default LLM handler so it applies flex routing when context says so.

        Use this for handlers stored on `app.*` that direct callers might invoke without
        going through get_override_llm_api_handler (e.g. task_v2_service uses
        `await app.LLM_API_HANDLER(...)` directly for metadata/summary calls). The
        wrapper preserves .llm_key so other code that introspects handlers still works.
        A US-only run calls the organization's own default model instead, its secondary one with `secondary`.
        """

        async def flex_aware_handler(*args: Any, **kwargs: Any) -> Any:
            platform_handler = handler
            us_only_key = run_us_only_llm_key(secondary=secondary)
            if us_only_key and LLMConfigRegistry.is_registered(us_only_key):
                platform_handler = LLMAPIHandlerFactory.get_llm_api_handler(us_only_key)
            non_flex_handler = LLMAPIHandlerFactory._maybe_get_non_flex_handler(platform_handler)
            if non_flex_handler is not None:
                return await non_flex_handler(*args, **kwargs)
            flex_handler = LLMAPIHandlerFactory._maybe_get_flex_handler(platform_handler)
            target = flex_handler if flex_handler is not None else platform_handler
            return await target(*args, **kwargs)

        # Preserve .llm_key on the wrapper so introspection (incl. _maybe_get_flex_handler
        # and observability tags) still finds the underlying default's key. For bound-method
        # handlers (LLMCaller.call from openrouter / OPENAI_COMPATIBLE paths), the key lives
        # on __self__ rather than the bound method itself — surface it directly so downstream
        # _maybe_get_flex_handler doesn't fall through to settings.LLM_KEY (which could route
        # the call to the wrong model family).
        flex_aware_handler.llm_key = (  # type: ignore[attr-defined]
            getattr(handler, "llm_key", None) or getattr(getattr(handler, "__self__", None), "llm_key", None)
        )
        return flex_aware_handler

    @staticmethod
    def get_override_llm_api_handler(override_llm_key: str | None, *, default: LLMAPIHandler) -> LLMAPIHandler:
        # Cloud flex routing applies only on the default-handler path (no explicit override).
        # Block/task-level `llm_key` overrides represent a deliberate caller choice — including
        # the GPT-4.1 fallback variants — and the existing contract on this method (see comment
        # below) is that explicit overrides honor the exact model choice. We respect that.
        # Flex routing is treated as default-path tier optimization, not a model rewriter.
        # Treat empty string as "no override" — block models persist `llm_key=""` rather than NULL.
        if not override_llm_key:
            non_flex_handler = LLMAPIHandlerFactory._maybe_get_non_flex_handler(default)
            if non_flex_handler is not None:
                return non_flex_handler
            flex_handler = LLMAPIHandlerFactory._maybe_get_flex_handler(default)
            if flex_handler is not None:
                return flex_handler
            return default
        override_llm_key = LLMAPIHandlerFactory.us_only_key_for_run(override_llm_key)
        context = skyvern_context.current()
        if context is not None and override_llm_key == context.org_default_llm_key:
            return _resolve_org_default_llm_handler(
                override_llm_key,
                context.organization_id if context else None,
                default,
            )
        organization_id = context.organization_id if context is not None else None
        if is_custom_llm_key(override_llm_key):
            raise_if_custom_llm_blocked(override_llm_key, organization_id)
        if is_custom_llm_key(override_llm_key) and not _custom_key_belongs_to_run_org(
            override_llm_key, organization_id
        ):
            LOG.warning(
                "Rejecting custom LLM override key not owned by the run's organization, using default",
                llm_key=override_llm_key,
                organization_id=organization_id,
            )
            return default
        try:
            # Explicit overrides should honor the exact model choice and skip experimentation reroutes.
            return LLMAPIHandlerFactory.get_llm_api_handler(override_llm_key)
        except Exception:
            LOG.warning(
                "Failed to get override LLM API handler, going to use the default.",
                override_llm_key=override_llm_key,
                exc_info=True,
            )
            return default

    @staticmethod
    def get_llm_api_handler_with_router(llm_key: str) -> LLMAPIHandler:
        llm_config = LLMConfigRegistry.get_config(llm_key)
        cached = LLMAPIHandlerFactory._router_handler_cache.get(llm_key)
        if cached is not None and LLMAPIHandlerFactory._router_handler_configs.get(llm_key) is llm_config:
            return cached
        if not isinstance(llm_config, LLMRouterConfig):
            raise InvalidLLMConfigError(llm_key)

        router = _build_litellm_router(llm_config)
        main_model_group = llm_config.main_model_group
        # Re-derived here (also computed inside _build_litellm_router) because the truncation-retry
        # and non-gemini-fallback paths in the handler below reference fallback_groups directly.
        fallback_groups: list[str]
        if not llm_config.fallback_model_group:
            fallback_groups = []
        elif isinstance(llm_config.fallback_model_group, str):
            fallback_groups = [llm_config.fallback_model_group]
        else:
            fallback_groups = list(llm_config.fallback_model_group)

        @traced(name=LLM_REQUEST_SPAN_NAME, tags=[llm_key])
        @_withholds_document_provider_text
        async def llm_api_handler_with_router_and_fallback(
            prompt: str,
            prompt_name: str,
            step: Step | None = None,
            task_v2: TaskV2 | None = None,
            thought: Thought | None = None,
            ai_suggestion: AISuggestion | None = None,
            workflow_run_block_id: str | None = None,
            screenshots: list[bytes] | None = None,
            parameters: dict[str, Any] | None = None,
            organization_id: str | None = None,
            tools: list | None = None,
            use_message_history: bool = False,
            raw_response: bool = False,
            window_dimension: Resolution | None = None,
            force_dict: bool = True,
            system_prompt: str | None = None,
            recording_attempt_id: str | None = None,
            interpretation_session_id: str | None = None,
        ) -> dict[str, Any] | Any:
            """
            Custom LLM API handler that utilizes the LiteLLM router and fallbacks to OpenAI GPT-4 Vision.

            Args:
                prompt: The prompt to generate completions for.
                step: The step object associated with the prompt.
                screenshots: The screenshots associated with the prompt.
                parameters: Additional parameters to be passed to the LLM router.

            Returns:
                The response from the LLM router.
            """
            require_us_only_route(llm_key)
            _assert_step_thought_block_exclusive(step, thought, workflow_run_block_id)
            start_time = time.perf_counter()
            _llm_span = otel_trace.get_current_span()
            _llm_span.set_attribute("llm_key", llm_key)
            _llm_span.set_attribute("llm_model", main_model_group)
            _llm_span.set_attribute("prompt_name", prompt_name)
            # handler_type distinguishes the three LLM entry points that share
            # the skyvern.llm.request span name. Dashboards filter on this attr.
            _llm_span.set_attribute("handler_type", "router_with_fallback")

            if parameters is None:
                parameters = LLMAPIHandlerFactory.get_api_parameters(llm_config, prompt_name)

            # Apply thinking budget optimization if settings are available
            thinking_budget_settings = _THINKING_BUDGET_SETTINGS.get()
            if thinking_budget_settings and prompt_name in thinking_budget_settings:
                new_budget = thinking_budget_settings[prompt_name]
                LLMAPIHandlerFactory._apply_thinking_budget_optimization(
                    parameters, new_budget, llm_config, prompt_name
                )
            elif prompt_name == EXTRACT_ACTION_PROMPT_NAME:
                # Apply default thinking budget for extract-actions (512) unless overridden by experiment
                LLMAPIHandlerFactory._apply_thinking_budget_optimization(
                    parameters, EXTRACT_ACTION_DEFAULT_THINKING_BUDGET, llm_config, prompt_name
                )
            else:
                # Apply default thinking budget for all other prompts to prevent unbounded reasoning
                LLMAPIHandlerFactory._apply_thinking_budget_optimization(
                    parameters, DEFAULT_THINKING_BUDGET, llm_config, prompt_name
                )

            LLMAPIHandlerFactory._apply_pinned_parameters(parameters, llm_config)

            context = skyvern_context.current()
            looked_up_secret_values = _current_secret_values_for_redaction()
            secret_lookup_failed = looked_up_secret_values is None
            secret_values = looked_up_secret_values or set()
            placeholder_ids = _current_placeholder_ids_for_redaction()
            prompt = _redact_prompt_text(prompt, secret_values, placeholder_ids) or ""
            system_prompt = _redact_prompt_text(system_prompt, secret_values, placeholder_ids)
            redacted_cached_static_prompt = (
                _redact_prompt_text(context.cached_static_prompt, secret_values, placeholder_ids) if context else None
            )
            is_speculative_step = step.is_speculative if step else False
            should_persist_llm_artifacts, artifact_targets = _get_artifact_targets_and_persist_flag(
                step, is_speculative_step, task_v2, thought, ai_suggestion
            )
            should_persist_llm_artifacts = should_persist_llm_artifacts and not secret_lookup_failed
            if secret_lookup_failed and step and is_speculative_step:
                # A stash left by an earlier call on this step must not be stored as this call's record.
                step.speculative_llm_metadata = None
            _should_bundle = step is not None and not is_speculative_step and context is not None

            artifacts: list[BulkArtifactCreationRequest | None] = []
            _bundle_hashed_href_map: bytes | None = None
            _bundle_prompt: bytes | None = None
            _bundle_request: bytes | None = None
            _bundle_response: bytes | None = None
            _bundle_parsed: bytes | None = None
            _bundle_rendered: bytes | None = None
            try:
                if context and context.hashed_href_map and should_persist_llm_artifacts:
                    if _should_bundle:
                        _bundle_hashed_href_map = json.dumps(context.hashed_href_map, indent=2).encode("utf-8")
                    else:
                        await _log_hashed_href_map_artifacts_if_needed(
                            artifacts,
                            context,
                            step,
                            task_v2,
                            thought,
                            ai_suggestion,
                            is_speculative_step=is_speculative_step,
                        )

                llm_prompt_value = prompt
                # Pre-request artifact persistence cluster. Covers prompt + screenshot
                # staging before the LLM call. The hot cost is inside the non-bundled
                # branch (prepare_llm_artifact → S3 upload).
                _tracer = otel_trace.get_tracer("skyvern")
                with traced_span(_tracer, "skyvern.llm.artifact.pre_request") as _pre_span:
                    apply_context_attrs(_pre_span)
                    _pre_span.set_attribute("bundled", bool(_should_bundle))
                    _pre_span.set_attribute("persist", bool(should_persist_llm_artifacts))
                    if should_persist_llm_artifacts:
                        if _should_bundle:
                            _bundle_prompt = llm_prompt_value.encode("utf-8")
                            if screenshots and step:
                                app.ARTIFACT_MANAGER.accumulate_screenshot_to_step_archive(
                                    step=step,
                                    screenshots=screenshots,
                                    artifact_type=ArtifactType.SCREENSHOT_LLM,
                                )
                        else:
                            artifacts.append(
                                await app.ARTIFACT_MANAGER.prepare_llm_artifact(
                                    data=llm_prompt_value.encode("utf-8"),
                                    artifact_type=ArtifactType.LLM_PROMPT,
                                    screenshots=screenshots,
                                    **artifact_targets,
                                )
                            )
                screenshots = _llm_screenshots_for_call(screenshots, llm_config, context, prompt_name, step)
                llm_screenshots_enabled = _llm_screenshots_enabled_metric(llm_config, context, prompt_name, step)
                _set_llm_context_attrs(_llm_span, screenshots=screenshots, is_speculative_step=is_speculative_step)

                # Build messages and apply caching in one step
                messages = await llm_messages_builder(prompt, screenshots, llm_config.add_assistant_prefix)

                # Prepend system message for role separation (e.g., workflow copilot)
                if system_prompt:
                    messages = [LLMAPIHandlerFactory._system_message(system_prompt, prompt_name, llm_config)] + messages

                async def _log_llm_request_artifact(model_label: str, vertex_cache_attached_flag: bool) -> str:
                    llm_request_payload = {
                        "model": model_label,
                        "messages": messages,
                        **parameters,
                        "vertex_cache_attached": vertex_cache_attached_flag,
                    }
                    llm_request_json = json.dumps(llm_request_payload)
                    if should_persist_llm_artifacts and not _should_bundle:
                        artifacts.append(
                            await app.ARTIFACT_MANAGER.prepare_llm_artifact(
                                data=llm_request_json.encode("utf-8"),
                                artifact_type=ArtifactType.LLM_REQUEST,
                                **artifact_targets,
                            )
                        )
                    return llm_request_json

                # Inject context caching system message when available
                # IMPORTANT: Only inject for extract-actions prompt to avoid contaminating other prompts
                # (e.g., check-user-goal) with the extract-action schema
                try:
                    if (
                        context
                        and redacted_cached_static_prompt
                        and prompt_name == EXTRACT_ACTION_PROMPT_NAME
                        and uses_only_anthropic_models(llm_config)
                        and LLMAPIHandlerFactory._cache_static_prompt_for_anthropic(
                            messages,
                            redacted_cached_static_prompt,
                            _redact_prompt_text(context.cached_task_prompt, secret_values, placeholder_ids),
                        )
                    ):
                        LOG.info("Applied Anthropic prompt caching", sampling=True)
                    if (
                        prompt_name in CHECK_USER_GOAL_PROMPT_NAMES
                        and uses_only_anthropic_models(llm_config)
                        and LLMAPIHandlerFactory._cache_check_user_goal_prefix(
                            messages, {"cache_control": {"type": "ephemeral"}}
                        )
                    ):
                        LOG.info("Applied Anthropic prompt caching", sampling=True)
                    if takes_openai_cache_marks(llm_config) and LLMAPIHandlerFactory._mark_prompt_for_openai(
                        messages,
                        prompt_name,
                        redacted_cached_static_prompt,
                        _redact_prompt_text(context.cached_task_prompt, secret_values, placeholder_ids)
                        if context
                        else None,
                    ):
                        LOG.info("Applied OpenAI prompt cache marks", prompt_name=prompt_name, sampling=True)
                    if (
                        context
                        and redacted_cached_static_prompt
                        and prompt_name == EXTRACT_ACTION_PROMPT_NAME  # Only inject for extract-actions
                        and isinstance(llm_config, LLMConfig)
                        and isinstance(llm_config.model_name, str)
                    ):
                        # Check if this is an OpenAI model
                        if (
                            llm_config.model_name.startswith("gpt-")
                            or llm_config.model_name.startswith("o1-")
                            or llm_config.model_name.startswith("o3-")
                        ):
                            # For OpenAI models, we need to add the cached content as a system message
                            # and mark it for caching using the cache_control parameter
                            caching_system_message = {
                                "role": "system",
                                "content": [
                                    {
                                        "type": "text",
                                        "text": redacted_cached_static_prompt,
                                    }
                                ],
                            }
                            messages = [caching_system_message] + messages
                            LOG.info(
                                "Applied OpenAI context caching",
                                prompt_name=prompt_name,
                                model=llm_config.model_name,
                            )
                except Exception as e:
                    LOG.warning("Failed to apply context caching system message", error=str(e), exc_info=True)

                cache_resource_name = getattr(context, "vertex_cache_name", None)
                cache_variant = getattr(context, "vertex_cache_variant", None)
                primary_model_dict = _get_primary_model_dict(router, main_model_group)
                should_attach_vertex_cache = bool(
                    cache_resource_name is not None
                    and prompt_name == EXTRACT_ACTION_PROMPT_NAME
                    and getattr(context, "use_prompt_caching", False)
                    and main_model_group
                    and "gemini" in main_model_group.lower()
                    and "gemini-4-" not in main_model_group.lower()
                    and primary_model_dict is not None
                )

                model_used = main_model_group
                llm_request_json = ""
                llm_duration_seconds = 0.0

                async def _call_primary_with_vertex_cache(
                    cache_name: str,
                    cache_variant_name: str | None,
                ) -> tuple[ModelResponse, str, str]:
                    nonlocal llm_duration_seconds
                    if primary_model_dict is None:
                        raise ValueError("Primary router model missing configuration")
                    litellm_params = copy.deepcopy(primary_model_dict.get("litellm_params") or {})
                    if not litellm_params:
                        raise ValueError("Primary router model missing litellm_params")
                    active_params = copy.deepcopy(litellm_params)
                    active_params.update(parameters)
                    active_params["cached_content"] = cache_name
                    # Deployment-level timeout (flex tiers carry their own) wins; passing `timeout`
                    # as an explicit kwarg as well would collide with this entry on unpacking.
                    active_params.setdefault("timeout", settings.LLM_CONFIG_TIMEOUT)
                    request_model = active_params.pop("model", primary_model_dict.get("model_name", main_model_group))

                    # Clone messages to avoid modifying original list which is needed for fallback
                    active_messages = copy.deepcopy(messages)

                    # Strip static prompt from the request messages because it's already in the cache
                    # Sending it again causes double-billing (once cached, once uncached)
                    if redacted_cached_static_prompt:
                        prompt_stripped = LLMAPIHandlerFactory._strip_static_prompt_from_messages(
                            active_messages, redacted_cached_static_prompt
                        )

                        if prompt_stripped:
                            LOG.info(
                                "Stripped static prompt from cached request to avoid double-billing", sampling=True
                            )
                        else:
                            LOG.warning("Could not find static prompt to strip from cached request")

                    LOG.info(
                        "Adding Vertex AI cache reference to primary Gemini request",
                        sampling=True,
                        prompt_name=prompt_name,
                        primary_model=main_model_group,
                        fallback_model=llm_config.fallback_model_group,
                        cache_name=cache_name,
                        cache_key=getattr(context, "vertex_cache_key", None),
                        cache_variant=cache_variant_name,
                    )
                    request_payload_json = await _log_llm_request_artifact(request_model, True)
                    _llm_call_start = time.perf_counter()
                    try:
                        response = await litellm.acompletion(
                            model=request_model,
                            messages=active_messages,
                            drop_params=True,
                            **active_params,
                        )
                    finally:
                        llm_duration_seconds += time.perf_counter() - _llm_call_start
                    return response, request_model, request_payload_json

                async def _call_router_without_cache() -> tuple[ModelResponse, str]:
                    nonlocal llm_duration_seconds
                    request_payload_json = await _log_llm_request_artifact(llm_key, False)
                    _llm_call_start = time.perf_counter()
                    try:
                        # No timeout= kwarg: per-deployment litellm_params['timeout']
                        # wins, falling through to the Router-level default for
                        # deployments without an explicit value. See SKY-10200.
                        response = await router.acompletion(
                            model=main_model_group,
                            messages=messages,
                            drop_params=True,
                            **parameters,
                        )
                        LLMAPIHandlerFactory._record_served_service_tier(router, response)
                    finally:
                        llm_duration_seconds += time.perf_counter() - _llm_call_start
                    return response, request_payload_json

                try:
                    response: ModelResponse | None = None
                    primary_served = False
                    vertex_cache_response: ModelResponse | None = None
                    if should_attach_vertex_cache and cache_resource_name:
                        try:
                            response, direct_model_used, llm_request_json = await _call_primary_with_vertex_cache(
                                cache_resource_name,
                                cache_variant,
                            )
                            _emit_ember_model_usage_for_response(
                                response,
                                request_model=direct_model_used,
                                prompt_name=prompt_name,
                                cost=LLMAPIHandlerFactory.billed_cost_or_none(response),
                            )
                            model_used = response.model or direct_model_used
                            # This path invokes the primary deployment directly, so a
                            # successful response is primary-served by construction.
                            primary_served = True
                            vertex_cache_response = response
                        except CancelledError:
                            raise
                        except Exception as cache_error:
                            LOG.warning(
                                "Vertex cache primary call failed, retrying via router",
                                prompt_name=prompt_name,
                                error_type=type(cache_error).__name__,
                                cache_name=cache_resource_name,
                                cache_variant=cache_variant,
                            )
                            response = None

                    if response is None:
                        response, llm_request_json = await _call_router_without_cache()
                        _emit_ember_model_usage_for_response(
                            response,
                            request_model=main_model_group,
                            prompt_name=prompt_name,
                            cost=LLMAPIHandlerFactory.billed_cost_or_none(response),
                        )
                        response_model = response.model or main_model_group
                        model_used = response_model
                        served_group = LLMAPIHandlerFactory._served_model_group(router, response)
                        if served_group is not None:
                            primary_served = served_group == main_model_group
                        else:
                            # Provider labels can't distinguish deployments of the same model
                            # (e.g. flex vs standard tier), so without the serving deployment's
                            # identity, treat a primary-label match as primary-served.
                            primary_label = _primary_deployment_label(primary_model_dict)
                            primary_served = LLMAPIHandlerFactory._models_equivalent(
                                response_model, main_model_group
                            ) or (
                                primary_label is not None
                                and LLMAPIHandlerFactory._models_equivalent(response_model, primary_label)
                            )
                        if not primary_served:
                            LOG.info(
                                "LLM router fallback succeeded",
                                sampling=True,
                                llm_key=llm_key,
                                prompt_name=prompt_name,
                                primary_model=main_model_group,
                                fallback_model=response_model,
                                served_model_group=served_group,
                            )

                    if is_truncated_response(response) and fallback_groups and primary_served:
                        fallback_model = fallback_groups[0]
                        _usage = response.usage if hasattr(response, "usage") and response.usage else None
                        LOG.warning(
                            "LLM output truncated on primary model, retrying with fallback",
                            llm_key=llm_key,
                            prompt_name=prompt_name,
                            primary_model=main_model_group,
                            fallback_model=fallback_model,
                            prompt_tokens=getattr(_usage, "prompt_tokens", 0) if _usage else 0,
                            completion_tokens=getattr(_usage, "completion_tokens", 0) if _usage else 0,
                        )
                        fallback_params = {
                            k: v for k, v in parameters.items() if k not in ("max_completion_tokens", "max_tokens")
                        }
                        _llm_call_start = time.perf_counter()
                        try:
                            # No timeout= kwarg here either; see SKY-10200 note on
                            # the primary call site above.
                            response = await router.acompletion(
                                model=fallback_model,
                                messages=messages,
                                drop_params=True,
                                **fallback_params,
                            )
                            LLMAPIHandlerFactory._record_served_service_tier(router, response)
                            _emit_ember_model_usage_for_response(
                                response,
                                request_model=fallback_model,
                                prompt_name=prompt_name,
                                cost=LLMAPIHandlerFactory.billed_cost_or_none(response),
                            )
                        finally:
                            llm_duration_seconds += time.perf_counter() - _llm_call_start
                        model_used = response.model or fallback_model
                        if is_truncated_response(response):
                            _fb_usage = response.usage if hasattr(response, "usage") and response.usage else None
                            _fb_detail = getattr(_fb_usage, "completion_tokens_details", None) if _fb_usage else None
                            raise LLMOutputTruncatedError(
                                model=fallback_model,
                                prompt_tokens=getattr(_fb_usage, "prompt_tokens", 0) if _fb_usage else 0,
                                completion_tokens=(getattr(_fb_usage, "completion_tokens", 0) if _fb_usage else 0),
                                reasoning_tokens=(
                                    (getattr(_fb_detail, "reasoning_tokens", 0) or 0) if _fb_detail else 0
                                ),
                                finish_reason=_response_finish_reason(response),
                            )

                    # A content_filter response with empty content is a valid ModelResponse,
                    # so litellm's router fallback (which only fires on exceptions) never
                    # recovers it. Gemini's non-configurable safety filters block PII-heavy
                    # prompts that safety_settings=BLOCK_NONE cannot recover, so retrying on
                    # another Gemini tier hits the same block — jump straight to a non-Gemini
                    # group: the config's dedicated escape group when it names one, else the
                    # first non-Gemini group in the fallback chain. Fires for any Gemini model
                    # that produced the block, including a standard tier litellm already fell
                    # back to (SKY-11766, SKY-18083).
                    if is_content_filtered_response(response) and "gemini" in (model_used or "").lower():
                        non_gemini_fallback = llm_config.content_filter_fallback_model_group or next(
                            (group for group in fallback_groups if "gemini" not in group.lower()), None
                        )
                        if non_gemini_fallback is not None:
                            fallback_model = non_gemini_fallback
                            LOG.warning(
                                "LLM response blocked by content filter on Gemini, retrying with non-Gemini fallback",
                                llm_key=llm_key,
                                prompt_name=prompt_name,
                                filtered_model=model_used,
                                fallback_model=fallback_model,
                            )
                            _llm_call_start = time.perf_counter()
                            try:
                                # No timeout= kwarg here either; see SKY-10200 note on
                                # the primary call site above.
                                response = await router.acompletion(
                                    model=fallback_model,
                                    messages=messages,
                                    drop_params=True,
                                    **parameters,
                                )
                                LLMAPIHandlerFactory._record_served_service_tier(router, response)
                                _emit_ember_model_usage_for_response(
                                    response,
                                    request_model=fallback_model,
                                    prompt_name=prompt_name,
                                    cost=LLMAPIHandlerFactory.billed_cost_or_none(response),
                                )
                            finally:
                                llm_duration_seconds += time.perf_counter() - _llm_call_start
                            model_used = response.model or fallback_model

                # Error paths only set status=error, not token/cost attrs via
                # _enrich_llm_span — no response object exists so there's nothing to report.
                except (litellm.exceptions.APIError, *_TRANSIENT_LLM_DEPENDENCY_ERRORS) as e:
                    _llm_span.set_attribute("status", "error")
                    emit_llm_retry_chain_exhausted(
                        llm_key=llm_key,
                        error=e,
                        model=main_model_group,
                        prompt_name=prompt_name,
                        llm_config=llm_config,
                    )
                    raise LLMProviderErrorRetryableTask(llm_key, cause=e) from e
                except litellm.exceptions.ContextWindowExceededError as e:
                    duration_seconds = time.perf_counter() - start_time
                    _llm_span.set_attribute("status", "context_exceeded")
                    _log_llm_error(
                        "Context window exceeded",
                        e,
                        prompt_name,
                        llm_key=llm_key,
                        model=main_model_group,
                        prompt_name=prompt_name,
                        duration_seconds=duration_seconds,
                    )
                    raise SkyvernContextWindowExceededError(model=main_model_group, prompt_name=prompt_name) from e
                except JSONDecodeError as e:
                    # A dead upstream can answer HTTP 200 with an empty or truncated body. Already
                    # retryable through the ValueError branch below, but logged there as a token limit.
                    duration_seconds = time.perf_counter() - start_time
                    _llm_span.set_attribute("status", "error")
                    LOG.warning(
                        "LLM response body was not parseable JSON",
                        llm_key=llm_key,
                        model=main_model_group,
                        prompt_name=prompt_name,
                        body_length=_json_error_body_length(e),
                        duration_seconds=duration_seconds,
                    )
                    emit_llm_retry_chain_exhausted(
                        llm_key=llm_key,
                        error=e,
                        model=main_model_group,
                        prompt_name=prompt_name,
                        llm_config=llm_config,
                    )
                    raise LLMProviderErrorRetryableTask(llm_key, cause=e) from e
                except ValueError as e:
                    duration_seconds = time.perf_counter() - start_time
                    _llm_span.set_attribute("status", "error")
                    _log_llm_error(
                        "LLM token limit exceeded",
                        e,
                        prompt_name,
                        llm_key=llm_key,
                        model=main_model_group,
                        prompt_name=prompt_name,
                        duration_seconds=duration_seconds,
                    )
                    # A token-limit rejection is deterministic, so it leaves no exhaustion receipt.
                    raise LLMProviderErrorRetryableTask(llm_key, cause=e) from e
                except CancelledError:
                    # A cancellation here means the run is being stopped (elapsed-time timeout / user
                    # cancel) or a speculative step was intentionally cancelled. Either way it must
                    # propagate so the stop actually halts the run; never convert it to a provider error.
                    _duration = time.perf_counter() - start_time
                    _llm_span.set_attribute("status", "cancelled")
                    if is_speculative_step:
                        LOG.debug(
                            "LLM request cancelled (speculative step)",
                            llm_key=llm_key,
                            model=main_model_group,
                            prompt_name=prompt_name,
                            duration_seconds=_duration,
                        )
                    else:
                        LOG.warning(
                            "LLM request cancelled",
                            llm_key=llm_key,
                            model=main_model_group,
                            prompt_name=prompt_name,
                            duration_seconds=_duration,
                        )
                    raise
                except litellm.exceptions.RateLimitError as e:
                    duration_seconds = time.perf_counter() - start_time
                    _llm_span.set_attribute("status", "rate_limited")
                    LOG.warning(
                        "LLM request rate limited",
                        llm_key=llm_key,
                        model=main_model_group,
                        prompt_name=prompt_name,
                        duration_seconds=duration_seconds,
                    )
                    emit_llm_retry_chain_exhausted(
                        llm_key=llm_key,
                        error=e,
                        model=main_model_group,
                        prompt_name=prompt_name,
                        llm_config=llm_config,
                    )
                    raise LLMProviderError(llm_key, cause=e) from e
                except Exception as e:
                    duration_seconds = time.perf_counter() - start_time
                    _llm_span.set_attribute("status", "error")
                    _log_llm_error(
                        UNEXPECTED_LLM_ERROR_MESSAGE,
                        e,
                        prompt_name,
                        llm_key=llm_key,
                        model=main_model_group,
                        prompt_name=prompt_name,
                        duration_seconds=duration_seconds,
                    )
                    emit_llm_retry_chain_exhausted(
                        llm_key=llm_key,
                        error=e,
                        model=main_model_group,
                        prompt_name=prompt_name,
                        llm_config=llm_config,
                    )
                    raise LLMProviderError(llm_key, cause=e) from e

                llm_response_json = _safe_model_dump_json(response)
                if should_persist_llm_artifacts:
                    if _should_bundle:
                        _bundle_request = llm_request_json.encode("utf-8")
                        _bundle_response = llm_response_json.encode("utf-8")
                    else:
                        artifacts.append(
                            await app.ARTIFACT_MANAGER.prepare_llm_artifact(
                                data=llm_response_json.encode("utf-8"),
                                artifact_type=ArtifactType.LLM_RESPONSE,
                                **artifact_targets,
                            )
                        )
                prompt_tokens = 0
                completion_tokens = 0
                reasoning_tokens = 0
                cached_tokens = 0
                completion_token_detail = None
                cached_token_detail = None
                # FIXME: volcengine doesn't support litellm cost calculation.
                llm_cost = LLMAPIHandlerFactory.billed_cost_or_none(response) or 0.0
                prompt_tokens = 0
                completion_tokens = 0
                reasoning_tokens = 0
                cached_tokens = 0

                if hasattr(response, "usage") and response.usage:
                    prompt_tokens = getattr(response.usage, "prompt_tokens", 0)
                    completion_tokens = getattr(response.usage, "completion_tokens", 0)

                    # Extract reasoning tokens from completion_tokens_details
                    completion_token_detail = getattr(response.usage, "completion_tokens_details", None)
                    if completion_token_detail:
                        reasoning_tokens = getattr(completion_token_detail, "reasoning_tokens", 0) or 0

                    # Extract cached tokens from prompt_tokens_details
                    cached_token_detail = getattr(response.usage, "prompt_tokens_details", None)
                    if cached_token_detail:
                        cached_tokens = getattr(cached_token_detail, "cached_tokens", 0) or 0

                    # Fallback for Vertex/Gemini: LiteLLM exposes cache_read_input_tokens on usage
                    if cached_tokens == 0:
                        cached_tokens = getattr(response.usage, "cache_read_input_tokens", 0) or 0

                # Prefer the actual backing model returned by LiteLLM so we don't persist the
                # router group name (e.g. "GEMINI_3_0_FLASH_WITH_FALLBACK") when the router
                # falls back. Mirrors the pattern in llm_api_handler/call.
                # Phase 1 tradeoff: last_llm_model records the most recent model used in
                # the step. Downstream cost models attribute the full step_cost to it, which is accurate
                # only for single-model steps. For multi-model steps (router fallback,
                # secondary LLM) the attribution is lossy — resolved in Phase 2 by a
                # per-call tracking table.
                actual_model = _normalize_llm_model(getattr(response, "model", None) or model_used)
                if step:
                    await app.DATABASE.tasks.update_step(
                        task_id=step.task_id,
                        step_id=step.step_id,
                        organization_id=step.organization_id,
                        incremental_cost=llm_cost,
                        incremental_input_tokens=prompt_tokens if prompt_tokens > 0 else None,
                        incremental_output_tokens=completion_tokens if completion_tokens > 0 else None,
                        incremental_reasoning_tokens=reasoning_tokens if reasoning_tokens > 0 else None,
                        incremental_cached_tokens=cached_tokens if cached_tokens > 0 else None,
                        last_llm_model=actual_model,
                    )
                    if actual_model is not None:
                        step.last_llm_model = actual_model
                if thought:
                    await app.DATABASE.observer.update_thought(
                        thought_id=thought.observer_thought_id,
                        organization_id=thought.organization_id,
                        input_token_count=prompt_tokens if prompt_tokens > 0 else None,
                        output_token_count=completion_tokens if completion_tokens > 0 else None,
                        thought_cost=llm_cost,
                        reasoning_token_count=reasoning_tokens if reasoning_tokens > 0 else None,
                        cached_token_count=cached_tokens if cached_tokens > 0 else None,
                        last_llm_model=actual_model,
                    )
                if workflow_run_block_id:
                    # Atomic UPDATE: description gen (asyncio.create_task in
                    # execute_safe) races with the block's own execute() calls.
                    await _persist_block_llm_cost(
                        workflow_run_block_id, organization_id, context, llm_cost, prompt_name
                    )
                # Track LLM API handler duration, token counts, and cost
                organization_id = organization_id or (
                    step.organization_id if step else (thought.organization_id if thought else None)
                )
                duration_seconds = time.perf_counter() - start_time
                image_count, image_tokens, image_cost, image_source = _image_metrics_for_call(
                    screenshots, model_used or main_model_group, response
                )
                resolved_provider = _response_provider(response)
                service_tier, service_tier_source = _service_tier_with_provenance(response)
                # The cached call bypasses the router, which therefore cannot name the group that served it.
                served_model_group = (
                    main_model_group
                    if response is vertex_cache_response
                    else LLMAPIHandlerFactory._served_model_group(router, response)
                )
                LOG.info(
                    LLM_CALL_DURATION_MESSAGE,
                    reasoning_effort=_effective_reasoning_effort(parameters),
                    llm_key=llm_key,
                    model=_model_log_value("model", model_used),
                    # `model_used` is the router group, identical for the flex and fallback legs;
                    # without the served deployment the split between them is invisible.
                    served_model_group=_model_log_value("served_model_group", served_model_group),
                    **llm_fallback_log_fields(llm_config, llm_served_fallback_outcome(llm_config, served_model_group)),
                    service_tier_source=service_tier_source,
                    prompt_name=prompt_name,
                    duration_seconds=_generated_log_value("duration_seconds", duration_seconds),
                    llm_duration_seconds=_generated_log_value("llm_duration_seconds", llm_duration_seconds),
                    step_id=step.step_id if step else None,
                    thought_id=thought.observer_thought_id if thought else None,
                    organization_id=organization_id,
                    workflow_run_id=context.workflow_run_id if context else None,
                    task_id=context.task_id if context else None,
                    input_tokens=_generated_log_value("input_tokens", prompt_tokens if prompt_tokens > 0 else None),
                    output_tokens=_generated_log_value(
                        "output_tokens", completion_tokens if completion_tokens > 0 else None
                    ),
                    reasoning_tokens=_generated_log_value(
                        "reasoning_tokens", reasoning_tokens if reasoning_tokens > 0 else None
                    ),
                    cached_tokens=_generated_log_value("cached_tokens", cached_tokens if cached_tokens > 0 else None),
                    cache_creation_tokens=_generated_log_value(
                        "cache_creation_tokens", _cache_creation_tokens(getattr(response, "usage", None))
                    ),
                    llm_cost=_generated_log_value("llm_cost", llm_cost if llm_cost > 0 else None),
                    image_count=_generated_log_value("image_count", image_count if image_count > 0 else None),
                    image_tokens=_generated_log_value("image_tokens", image_tokens if image_tokens > 0 else None),
                    image_cost=_generated_log_value("image_cost", image_cost if image_cost > 0 else None),
                    image_tokens_source=image_source,
                    resolved_provider=resolved_provider,
                    service_tier=service_tier,
                    llm_screenshots_enabled=llm_screenshots_enabled,
                    **_slim_log_fields(context, prompt_name),
                    **_response_id_log_fields(response),
                    **_api_host_log_fields(response),
                    **_enrich_tree_log_fields(context, step),
                    **_consume_prompt_breakdown(context),
                    **_recording_correlation_fields(recording_attempt_id, interpretation_session_id),
                )

                enrich_llm_span = functools.partial(
                    _enrich_llm_span,
                    _llm_span,
                    model=model_used or main_model_group,
                    prompt_name=prompt_name,
                    prompt_tokens=int(prompt_tokens or 0),
                    completion_tokens=int(completion_tokens or 0),
                    reasoning_tokens=int(reasoning_tokens or 0),
                    cached_tokens=int(cached_tokens or 0),
                    latency_ms=int(duration_seconds * 1000),
                    llm_cost=float(llm_cost or 0.0),
                    image_tokens=int(image_tokens or 0),
                    image_cost=float(image_cost or 0.0),
                    image_count=int(image_count or 0),
                    recording_attempt_id=recording_attempt_id,
                    interpretation_session_id=interpretation_session_id,
                )
                enrich_llm_span(mark_completed=False)

                if raw_response:
                    content = response.choices[0].message.content if response.choices else None
                    parsed_response = content or ""
                else:
                    try:
                        parsed_response = parse_api_response(
                            response, llm_config.add_assistant_prefix, force_dict, prompt_name
                        )
                    except BaseLLMError as e:
                        _llm_span.set_attribute("status", "error")
                        e.llm_key = llm_key
                        e.prompt_name = prompt_name
                        raise
                parsed_response_json = json.dumps(parsed_response, indent=2)
                if should_persist_llm_artifacts:
                    if _should_bundle:
                        _bundle_parsed = parsed_response_json.encode("utf-8")
                    else:
                        artifacts.append(
                            await app.ARTIFACT_MANAGER.prepare_llm_artifact(
                                data=parsed_response_json.encode("utf-8"),
                                artifact_type=ArtifactType.LLM_RESPONSE_PARSED,
                                **artifact_targets,
                            )
                        )

                rendered_response_json = None
                if context and len(context.hashed_href_map) > 0:
                    llm_content = json.dumps(parsed_response)
                    rendered_content = _render_hashed_href_map(llm_content, context.hashed_href_map)
                    parsed_response = loads_with_repair(rendered_content)
                    rendered_response_json = json.dumps(parsed_response, indent=2)
                    if should_persist_llm_artifacts:
                        if _should_bundle:
                            _bundle_rendered = rendered_response_json.encode("utf-8")
                        else:
                            artifacts.append(
                                await app.ARTIFACT_MANAGER.prepare_llm_artifact(
                                    data=rendered_response_json.encode("utf-8"),
                                    artifact_type=ArtifactType.LLM_RESPONSE_RENDERED,
                                    **artifact_targets,
                                )
                            )

                enrich_llm_span()

                if step and is_speculative_step and not secret_lookup_failed:
                    step.speculative_llm_metadata = SpeculativeLLMMetadata(
                        prompt=llm_prompt_value,
                        llm_request_json=llm_request_json,
                        llm_response_json=llm_response_json,
                        parsed_response_json=parsed_response_json,
                        rendered_response_json=rendered_response_json,
                    )

                return parsed_response
            finally:
                # Post-response artifact persistence cluster. bulk_create_artifacts
                # does the S3 uploads + DB rows for every LLM artifact queued during
                # this request; the bundled-path archive accumulate is fast in-memory.
                _tracer = otel_trace.get_tracer("skyvern")
                with traced_span(_tracer, "skyvern.llm.artifact.post_response") as _post_span:
                    apply_context_attrs(_post_span)
                    _post_span.set_attribute("bundled", bool(_should_bundle))
                    # Count underlying artifacts (main + screenshots per request), not request wrappers.
                    _post_span.set_attribute(
                        "artifact_count", sum(len(a.artifacts) for a in artifacts if a is not None)
                    )
                    try:
                        await app.ARTIFACT_MANAGER.bulk_create_artifacts(artifacts)
                    except Exception:
                        LOG.error("Failed to persist artifacts", exc_info=True)
                    if _should_bundle and should_persist_llm_artifacts and step:
                        _ctx = skyvern_context.current()
                        app.ARTIFACT_MANAGER.accumulate_llm_call_to_archive(
                            step=step,
                            workflow_run_id=_ctx.workflow_run_id if _ctx else None,
                            workflow_run_block_id=_ctx.parent_workflow_run_block_id if _ctx else None,
                            run_id=_ctx.run_id if _ctx else None,
                            hashed_href_map=_bundle_hashed_href_map,
                            prompt=_bundle_prompt,
                            request=_bundle_request,
                            response=_bundle_response,
                            parsed_response=_bundle_parsed,
                            rendered_response=_bundle_rendered,
                        )

        llm_api_handler_with_router_and_fallback.llm_key = llm_key  # type: ignore[attr-defined]
        LLMAPIHandlerFactory._router_handler_cache[llm_key] = llm_api_handler_with_router_and_fallback
        LLMAPIHandlerFactory._router_handler_configs[llm_key] = llm_config
        return llm_api_handler_with_router_and_fallback

    @staticmethod
    def get_llm_api_handler(
        llm_key: str,
        base_parameters: dict[str, Any] | None = None,
    ) -> LLMAPIHandler:
        if settings.ENV == "local" and LLMConfigRegistry.get_config_issue(llm_key):
            return dummy_llm_api_handler

        try:
            llm_config = LLMConfigRegistry.get_config(llm_key)
        except InvalidLLMConfigError:
            return dummy_llm_api_handler

        if LLMConfigRegistry.is_router_config(llm_key):
            return LLMAPIHandlerFactory.get_llm_api_handler_with_router(llm_key)

        assert isinstance(llm_config, LLMConfig)
        should_cache_handler = not base_parameters
        if should_cache_handler:
            cached = LLMAPIHandlerFactory._handler_cache.get(llm_key)
            if cached is not None and cached[0] is llm_config:
                return cached[1]

        # For OpenRouter models, use LLMCaller which has native OpenRouter support.
        # Registry keys (e.g. OPENROUTER_DEEPSEEK_V4_FLASH) also route here when their
        # model_name is openrouter/* so usage.cost is tracked in get_call_stats.
        if LLMAPIHandlerFactory._openrouter_model_name(llm_key, llm_config):
            llm_caller = LLMCaller(llm_key=llm_key, base_parameters=base_parameters)
            handler = llm_caller.call
            if should_cache_handler:
                LLMAPIHandlerFactory._handler_cache[llm_key] = (llm_config, handler)
            return handler

        # For GitHub Copilot via OPENAI_COMPATIBLE, use LLMCaller for a custom header
        if llm_key == "OPENAI_COMPATIBLE" and LLMAPIHandlerFactory.is_github_copilot_endpoint():
            llm_caller = LLMCaller(llm_key=llm_key, base_parameters=base_parameters)
            handler = llm_caller.call
            if should_cache_handler:
                LLMAPIHandlerFactory._handler_cache[llm_key] = (llm_config, handler)
            return handler

        @traced(name=LLM_REQUEST_SPAN_NAME, tags=[llm_key])
        @_withholds_document_provider_text
        async def llm_api_handler(
            prompt: str,
            prompt_name: str,
            step: Step | None = None,
            task_v2: TaskV2 | None = None,
            thought: Thought | None = None,
            ai_suggestion: AISuggestion | None = None,
            workflow_run_block_id: str | None = None,
            screenshots: list[bytes] | None = None,
            parameters: dict[str, Any] | None = None,
            organization_id: str | None = None,
            tools: list | None = None,
            use_message_history: bool = False,
            raw_response: bool = False,
            window_dimension: Resolution | None = None,
            force_dict: bool = True,
            system_prompt: str | None = None,
            recording_attempt_id: str | None = None,
            interpretation_session_id: str | None = None,
        ) -> dict[str, Any] | Any:
            require_us_only_route(llm_key)
            _assert_step_thought_block_exclusive(step, thought, workflow_run_block_id)
            start_time = time.perf_counter()
            _llm_span = otel_trace.get_current_span()
            # handler_type distinguishes the three LLM entry points that share
            # the skyvern.llm.request span name. Dashboards filter on this attr.
            _llm_span.set_attribute("handler_type", "single_handler")
            _llm_span.set_attribute("llm_key", llm_key)
            _llm_span.set_attribute("llm_model", llm_config.model_name)
            _llm_span.set_attribute("prompt_name", prompt_name)
            active_parameters = dict(base_parameters or {})
            if parameters is None:
                parameters = LLMAPIHandlerFactory.get_api_parameters(llm_config, prompt_name)

            active_parameters.update(parameters)
            if llm_config.litellm_params:  # type: ignore
                active_parameters.update(llm_config.litellm_params)  # type: ignore

            if "timeout" not in active_parameters:
                active_parameters["timeout"] = settings.LLM_CONFIG_TIMEOUT

            # A custom LLM may declare its own thinking budget via extra_parameters; the platform's
            # default thinking-budget optimization must not overwrite it (nor in-place mutate the
            # nested dict retained in llm_config.litellm_params via the shallow merge above). SKY-13345.
            customer_owns_thinking = LLMAPIHandlerFactory._custom_llm_owns_thinking(llm_key, active_parameters)
            # Apply thinking budget optimization if settings are available
            thinking_budget_settings = _THINKING_BUDGET_SETTINGS.get()
            if customer_owns_thinking:
                pass
            elif thinking_budget_settings and prompt_name in thinking_budget_settings:
                new_budget = thinking_budget_settings[prompt_name]
                LLMAPIHandlerFactory._apply_thinking_budget_optimization(
                    active_parameters, new_budget, llm_config, prompt_name
                )
            elif prompt_name == EXTRACT_ACTION_PROMPT_NAME:
                # Apply default thinking budget for extract-actions (512) unless overridden by experiment
                LLMAPIHandlerFactory._apply_thinking_budget_optimization(
                    active_parameters, EXTRACT_ACTION_DEFAULT_THINKING_BUDGET, llm_config, prompt_name
                )
            else:
                # Apply default thinking budget for all other prompts to prevent unbounded reasoning
                LLMAPIHandlerFactory._apply_thinking_budget_optimization(
                    active_parameters, DEFAULT_THINKING_BUDGET, llm_config, prompt_name
                )

            LLMAPIHandlerFactory._apply_pinned_parameters(active_parameters, llm_config)

            context = skyvern_context.current()
            looked_up_secret_values = _current_secret_values_for_redaction()
            secret_lookup_failed = looked_up_secret_values is None
            secret_values = looked_up_secret_values or set()
            placeholder_ids = _current_placeholder_ids_for_redaction()
            prompt = _redact_prompt_text(prompt, secret_values, placeholder_ids) or ""
            system_prompt = _redact_prompt_text(system_prompt, secret_values, placeholder_ids)
            redacted_cached_static_prompt = (
                _redact_prompt_text(context.cached_static_prompt, secret_values, placeholder_ids) if context else None
            )
            is_speculative_step = step.is_speculative if step else False
            should_persist_llm_artifacts, artifact_targets = _get_artifact_targets_and_persist_flag(
                step, is_speculative_step, task_v2, thought, ai_suggestion
            )
            should_persist_llm_artifacts = should_persist_llm_artifacts and not secret_lookup_failed
            if secret_lookup_failed and step and is_speculative_step:
                # A stash left by an earlier call on this step must not be stored as this call's record.
                step.speculative_llm_metadata = None
            _should_bundle = step is not None and not is_speculative_step and context is not None

            artifacts: list[BulkArtifactCreationRequest | None] = []
            _bundle_hashed_href_map: bytes | None = None
            _bundle_prompt: bytes | None = None
            _bundle_request: bytes | None = None
            _bundle_response: bytes | None = None
            _bundle_parsed: bytes | None = None
            _bundle_rendered: bytes | None = None
            try:
                if context and context.hashed_href_map and should_persist_llm_artifacts:
                    if _should_bundle:
                        _bundle_hashed_href_map = json.dumps(context.hashed_href_map, indent=2).encode("utf-8")
                    else:
                        await _log_hashed_href_map_artifacts_if_needed(
                            artifacts,
                            context,
                            step,
                            task_v2,
                            thought,
                            ai_suggestion,
                            is_speculative_step=is_speculative_step,
                        )

                llm_prompt_value = prompt
                # Pre-request artifact persistence cluster. Covers prompt + screenshot
                # staging before the LLM call. The hot cost is inside the non-bundled
                # branch (prepare_llm_artifact → S3 upload).
                _tracer = otel_trace.get_tracer("skyvern")
                with traced_span(_tracer, "skyvern.llm.artifact.pre_request") as _pre_span:
                    apply_context_attrs(_pre_span)
                    _pre_span.set_attribute("bundled", bool(_should_bundle))
                    _pre_span.set_attribute("persist", bool(should_persist_llm_artifacts))
                    if should_persist_llm_artifacts:
                        if _should_bundle:
                            _bundle_prompt = llm_prompt_value.encode("utf-8")
                            if screenshots and step:
                                app.ARTIFACT_MANAGER.accumulate_screenshot_to_step_archive(
                                    step=step,
                                    screenshots=screenshots,
                                    artifact_type=ArtifactType.SCREENSHOT_LLM,
                                )
                        else:
                            artifacts.append(
                                await app.ARTIFACT_MANAGER.prepare_llm_artifact(
                                    data=llm_prompt_value.encode("utf-8"),
                                    artifact_type=ArtifactType.LLM_PROMPT,
                                    screenshots=screenshots,
                                    **artifact_targets,
                                )
                            )

                screenshots = _llm_screenshots_for_call(screenshots, llm_config, context, prompt_name, step)
                llm_screenshots_enabled = _llm_screenshots_enabled_metric(llm_config, context, prompt_name, step)
                _set_llm_context_attrs(_llm_span, screenshots=screenshots, is_speculative_step=is_speculative_step)

                model_name = llm_config.model_name

                messages = await llm_messages_builder(prompt, screenshots, llm_config.add_assistant_prefix)

                # Prepend system message for role separation (e.g., workflow copilot)
                if system_prompt:
                    messages = [LLMAPIHandlerFactory._system_message(system_prompt, prompt_name, llm_config)] + messages

                # Inject context caching system message when available
                # IMPORTANT: Only inject for extract-actions prompt to avoid contaminating other prompts
                # (e.g., check-user-goal) with the extract-action schema
                try:
                    if (
                        context
                        and redacted_cached_static_prompt
                        and prompt_name == EXTRACT_ACTION_PROMPT_NAME
                        and uses_only_anthropic_models(llm_config)
                        and LLMAPIHandlerFactory._cache_static_prompt_for_anthropic(
                            messages,
                            redacted_cached_static_prompt,
                            _redact_prompt_text(context.cached_task_prompt, secret_values, placeholder_ids),
                        )
                    ):
                        LOG.info("Applied Anthropic prompt caching", sampling=True)
                    if (
                        prompt_name in CHECK_USER_GOAL_PROMPT_NAMES
                        and uses_only_anthropic_models(llm_config)
                        and LLMAPIHandlerFactory._cache_check_user_goal_prefix(
                            messages, {"cache_control": {"type": "ephemeral"}}
                        )
                    ):
                        LOG.info("Applied Anthropic prompt caching", sampling=True)
                    if takes_openai_cache_marks(llm_config) and LLMAPIHandlerFactory._mark_prompt_for_openai(
                        messages,
                        prompt_name,
                        redacted_cached_static_prompt,
                        _redact_prompt_text(context.cached_task_prompt, secret_values, placeholder_ids)
                        if context
                        else None,
                    ):
                        LOG.info("Applied OpenAI prompt cache marks", prompt_name=prompt_name, sampling=True)
                    if (
                        context
                        and redacted_cached_static_prompt
                        and prompt_name == EXTRACT_ACTION_PROMPT_NAME  # Only inject for extract-actions
                        and isinstance(llm_config, LLMConfig)
                        and isinstance(llm_config.model_name, str)
                        and not takes_openai_cache_marks(llm_config)
                    ):
                        # Check if this is an OpenAI model
                        if (
                            llm_config.model_name.startswith("gpt-")
                            or llm_config.model_name.startswith("o1-")
                            or llm_config.model_name.startswith("o3-")
                        ):
                            # For OpenAI models, we need to add the cached content as a system message
                            # and mark it for caching using the cache_control parameter
                            caching_system_message = {
                                "role": "system",
                                "content": [
                                    {
                                        "type": "text",
                                        "text": redacted_cached_static_prompt,
                                    }
                                ],
                            }
                            messages = [caching_system_message] + messages
                            LOG.info(
                                "Applied OpenAI context caching",
                                prompt_name=prompt_name,
                                model=llm_config.model_name,
                            )
                except Exception as e:
                    LOG.warning("Failed to apply context caching system message", error=str(e), exc_info=True)

                # Add Vertex AI cache reference only for the intended cached prompt
                vertex_cache_attached = False
                cache_resource_name = getattr(context, "vertex_cache_name", None)
                if (
                    cache_resource_name
                    and prompt_name == EXTRACT_ACTION_PROMPT_NAME
                    and getattr(context, "use_prompt_caching", False)
                    and "gemini" in model_name.lower()
                    and "gemini-4-" not in model_name.lower()
                ):
                    active_parameters["cached_content"] = cache_resource_name
                    vertex_cache_attached = True
                    LOG.info(
                        "Adding Vertex AI cache reference to request",
                        prompt_name=prompt_name,
                        cache_attached=True,
                        cache_name=cache_resource_name,
                        cache_key=getattr(context, "vertex_cache_key", None),
                        cache_variant=getattr(context, "vertex_cache_variant", None),
                    )
                elif "cached_content" in active_parameters:
                    removed_cache = active_parameters.pop("cached_content", None)
                    if removed_cache:
                        LOG.info(
                            "Removed Vertex AI cache reference from request",
                            prompt_name=prompt_name,
                            cache_was_attached=True,
                            cache_name=cache_resource_name,
                            cache_key=getattr(context, "vertex_cache_key", None),
                            cache_variant=getattr(context, "vertex_cache_variant", None),
                        )

                llm_request_payload = {
                    "model": model_name,
                    "messages": messages,
                    # we're not using active_parameters here because it may contain sensitive information
                    **parameters,
                    "vertex_cache_attached": vertex_cache_attached,
                }
                llm_request_json = json.dumps(llm_request_payload)
                if should_persist_llm_artifacts:
                    if _should_bundle:
                        _bundle_request = llm_request_json.encode("utf-8")
                    else:
                        artifacts.append(
                            await app.ARTIFACT_MANAGER.prepare_llm_artifact(
                                data=llm_request_json.encode("utf-8"),
                                artifact_type=ArtifactType.LLM_REQUEST,
                                **artifact_targets,
                            )
                        )

                # Strip static prompt from the request messages because it's already in the cache
                # Sending it again causes double-billing (once cached, once uncached)
                active_messages = messages
                if vertex_cache_attached and redacted_cached_static_prompt:
                    active_messages = copy.deepcopy(messages)
                    prompt_stripped = LLMAPIHandlerFactory._strip_static_prompt_from_messages(
                        active_messages, redacted_cached_static_prompt
                    )

                    if prompt_stripped:
                        LOG.info("Stripped static prompt from cached request to avoid double-billing", sampling=True)
                    else:
                        LOG.warning("Could not find static prompt to strip from cached request")

                t_llm_request = time.perf_counter()
                llm_duration_seconds = 0.0
                try:
                    await _validate_custom_llm_api_base(llm_key, llm_config)
                    # TODO (kerem): add a retry mechanism to this call (acompletion_with_retries)
                    # TODO (kerem): use litellm fallbacks? https://litellm.vercel.app/docs/tutorials/fallbacks#how-does-completion_with_fallbacks-work
                    # num_retries>0 lets litellm back off + retry transient errors (429/timeout) instead of failing the run.
                    # Only set when configured, so the default direct call stays kwarg-identical to the router variant.
                    if settings.LLM_DIRECT_NUM_RETRIES > 0:
                        active_parameters.setdefault("num_retries", settings.LLM_DIRECT_NUM_RETRIES)
                    async with _custom_llm_http_client(
                        llm_key, llm_config, active_parameters["timeout"]
                    ) as custom_http_client:
                        if custom_http_client is not None:
                            active_parameters["client"] = custom_http_client
                        response = await litellm.acompletion(
                            model=model_name,
                            messages=active_messages,
                            drop_params=True,  # Drop unsupported parameters gracefully
                            **active_parameters,
                        )
                    llm_duration_seconds = time.perf_counter() - t_llm_request
                    _emit_ember_model_usage_for_response(
                        response,
                        request_model=model_name,
                        prompt_name=prompt_name,
                        cost=LLMAPIHandlerFactory.billed_cost_or_none(response),
                    )
                # Error paths only set status=error, not token/cost attrs via
                # _enrich_llm_span — no response object exists so there's nothing to report.
                except (litellm.exceptions.APIError, *_TRANSIENT_LLM_DEPENDENCY_ERRORS) as e:
                    _llm_span.set_attribute("status", "error")
                    emit_llm_retry_chain_exhausted(
                        llm_key=llm_key,
                        error=e,
                        model=model_name,
                        prompt_name=prompt_name,
                    )
                    raise LLMProviderErrorRetryableTask(llm_key, cause=e) from e
                except litellm.exceptions.ContextWindowExceededError as e:
                    duration_seconds = time.perf_counter() - start_time
                    _llm_span.set_attribute("status", "context_exceeded")
                    _log_llm_error(
                        "Context window exceeded",
                        e,
                        prompt_name,
                        llm_key=llm_key,
                        model=model_name,
                        prompt_name=prompt_name,
                        duration_seconds=duration_seconds,
                    )
                    raise SkyvernContextWindowExceededError(model=model_name, prompt_name=prompt_name) from e
                except CancelledError:
                    # A cancellation here means the run is being stopped (elapsed-time timeout / user
                    # cancel) or a speculative step was intentionally cancelled. Either way it must
                    # propagate so the stop actually halts the run; never convert it to a provider error.
                    t_llm_cancelled = time.perf_counter()
                    _llm_span.set_attribute("status", "cancelled")
                    if is_speculative_step:
                        LOG.debug(
                            "LLM request cancelled (speculative step)",
                            llm_key=llm_key,
                            model=model_name,
                            prompt_name=prompt_name,
                            duration=t_llm_cancelled - t_llm_request,
                        )
                    else:
                        LOG.warning(
                            "LLM request cancelled",
                            llm_key=llm_key,
                            model=model_name,
                            prompt_name=prompt_name,
                            duration=t_llm_cancelled - t_llm_request,
                        )
                    raise
                except litellm.exceptions.RateLimitError as e:
                    duration_seconds = time.perf_counter() - start_time
                    _llm_span.set_attribute("status", "rate_limited")
                    LOG.warning(
                        "LLM request rate limited",
                        llm_key=llm_key,
                        model=model_name,
                        prompt_name=prompt_name,
                        duration_seconds=duration_seconds,
                    )
                    emit_llm_retry_chain_exhausted(
                        llm_key=llm_key,
                        error=e,
                        model=model_name,
                        prompt_name=prompt_name,
                    )
                    raise LLMProviderError(llm_key, cause=e) from e
                except JSONDecodeError as e:
                    # A dead upstream can answer HTTP 200 with an empty or truncated body, which fails
                    # parsing after the status check; that is a transient fault, not a bad request.
                    duration_seconds = time.perf_counter() - start_time
                    _llm_span.set_attribute("status", "error")
                    LOG.warning(
                        "LLM response body was not parseable JSON",
                        llm_key=llm_key,
                        model=model_name,
                        prompt_name=prompt_name,
                        body_length=_json_error_body_length(e),
                        duration_seconds=duration_seconds,
                    )
                    emit_llm_retry_chain_exhausted(
                        llm_key=llm_key,
                        error=e,
                        model=model_name,
                        prompt_name=prompt_name,
                    )
                    raise LLMProviderErrorRetryableTask(llm_key, cause=e) from e
                except Exception as e:
                    duration_seconds = time.perf_counter() - start_time
                    _llm_span.set_attribute("status", "error")
                    _log_llm_error(
                        UNEXPECTED_LLM_ERROR_MESSAGE,
                        e,
                        prompt_name,
                        llm_key=llm_key,
                        model=model_name,
                        prompt_name=prompt_name,
                        duration_seconds=duration_seconds,
                    )
                    emit_llm_retry_chain_exhausted(
                        llm_key=llm_key,
                        error=e,
                        model=model_name,
                        prompt_name=prompt_name,
                    )
                    raise LLMProviderError(llm_key, cause=e) from e

                llm_response_json = _safe_model_dump_json(response)
                if should_persist_llm_artifacts:
                    if _should_bundle:
                        _bundle_response = llm_response_json.encode("utf-8")
                    else:
                        artifacts.append(
                            await app.ARTIFACT_MANAGER.prepare_llm_artifact(
                                data=llm_response_json.encode("utf-8"),
                                artifact_type=ArtifactType.LLM_RESPONSE,
                                **artifact_targets,
                            )
                        )

                prompt_tokens = 0
                completion_tokens = 0
                reasoning_tokens = 0
                cached_tokens = 0
                completion_token_detail = None
                cached_token_detail = None
                # FIXME: volcengine doesn't support litellm cost calculation.
                llm_cost = LLMAPIHandlerFactory.billed_cost_or_none(response) or 0.0
                prompt_tokens = 0
                completion_tokens = 0
                reasoning_tokens = 0
                cached_tokens = 0

                if hasattr(response, "usage") and response.usage:
                    prompt_tokens = getattr(response.usage, "prompt_tokens", 0)
                    completion_tokens = getattr(response.usage, "completion_tokens", 0)

                    # Extract reasoning tokens from completion_tokens_details
                    completion_token_detail = getattr(response.usage, "completion_tokens_details", None)
                    if completion_token_detail:
                        reasoning_tokens = getattr(completion_token_detail, "reasoning_tokens", 0) or 0

                    # Extract cached tokens from prompt_tokens_details
                    cached_token_detail = getattr(response.usage, "prompt_tokens_details", None)
                    if cached_token_detail:
                        cached_tokens = getattr(cached_token_detail, "cached_tokens", 0) or 0

                    # Fallback for Vertex/Gemini: LiteLLM exposes cache_read_input_tokens on usage
                    if cached_tokens == 0:
                        cached_tokens = getattr(response.usage, "cache_read_input_tokens", 0) or 0

                _log_vertex_cache_hit_if_needed(context, prompt_name, model_name, cached_tokens)

                actual_model = _normalize_llm_model(getattr(response, "model", None) or model_name)
                if step:
                    await app.DATABASE.tasks.update_step(
                        task_id=step.task_id,
                        step_id=step.step_id,
                        organization_id=step.organization_id,
                        incremental_cost=llm_cost,
                        incremental_input_tokens=prompt_tokens if prompt_tokens > 0 else None,
                        incremental_output_tokens=completion_tokens if completion_tokens > 0 else None,
                        incremental_reasoning_tokens=reasoning_tokens if reasoning_tokens > 0 else None,
                        incremental_cached_tokens=cached_tokens if cached_tokens > 0 else None,
                        last_llm_model=actual_model,
                    )
                    if actual_model is not None:
                        step.last_llm_model = actual_model
                if thought:
                    await app.DATABASE.observer.update_thought(
                        thought_id=thought.observer_thought_id,
                        organization_id=thought.organization_id,
                        input_token_count=prompt_tokens if prompt_tokens > 0 else None,
                        output_token_count=completion_tokens if completion_tokens > 0 else None,
                        reasoning_token_count=reasoning_tokens if reasoning_tokens > 0 else None,
                        cached_token_count=cached_tokens if cached_tokens > 0 else None,
                        thought_cost=llm_cost,
                        last_llm_model=actual_model,
                    )
                if workflow_run_block_id:
                    await _persist_block_llm_cost(
                        workflow_run_block_id, organization_id, context, llm_cost, prompt_name
                    )
                # Track LLM API handler duration, token counts, and cost
                organization_id = organization_id or (
                    step.organization_id if step else (thought.organization_id if thought else None)
                )
                duration_seconds = time.perf_counter() - start_time
                image_count, image_tokens, image_cost, image_source = _image_metrics_for_call(
                    screenshots, actual_model or llm_config.model_name, response
                )
                resolved_provider = _response_provider(response)
                service_tier, service_tier_source = _service_tier_with_provenance(response)
                LOG.info(
                    LLM_CALL_DURATION_MESSAGE,
                    reasoning_effort=_effective_reasoning_effort(active_parameters),
                    llm_key=llm_key,
                    prompt_name=prompt_name,
                    model=_model_log_value("model", llm_config.model_name),
                    duration_seconds=_generated_log_value("duration_seconds", duration_seconds),
                    llm_duration_seconds=_generated_log_value("llm_duration_seconds", llm_duration_seconds),
                    step_id=step.step_id if step else None,
                    thought_id=thought.observer_thought_id if thought else None,
                    organization_id=organization_id,
                    workflow_run_id=context.workflow_run_id if context else None,
                    task_id=context.task_id if context else None,
                    input_tokens=_generated_log_value("input_tokens", prompt_tokens if prompt_tokens > 0 else None),
                    output_tokens=_generated_log_value(
                        "output_tokens", completion_tokens if completion_tokens > 0 else None
                    ),
                    reasoning_tokens=_generated_log_value(
                        "reasoning_tokens", reasoning_tokens if reasoning_tokens > 0 else None
                    ),
                    cached_tokens=_generated_log_value("cached_tokens", cached_tokens if cached_tokens > 0 else None),
                    cache_creation_tokens=_generated_log_value(
                        "cache_creation_tokens", _cache_creation_tokens(getattr(response, "usage", None))
                    ),
                    llm_cost=_generated_log_value("llm_cost", llm_cost if llm_cost > 0 else None),
                    image_count=_generated_log_value("image_count", image_count if image_count > 0 else None),
                    image_tokens=_generated_log_value("image_tokens", image_tokens if image_tokens > 0 else None),
                    image_cost=_generated_log_value("image_cost", image_cost if image_cost > 0 else None),
                    image_tokens_source=image_source,
                    resolved_provider=resolved_provider,
                    service_tier=service_tier,
                    # No served deployment on this path, so no tier is ever recovered here; the
                    # provenance exists so a facet on it does not silently drop non-router traffic.
                    service_tier_source=service_tier_source,
                    llm_screenshots_enabled=llm_screenshots_enabled,
                    **_slim_log_fields(context, prompt_name),
                    **_response_id_log_fields(response),
                    **_api_host_log_fields(response),
                    **_enrich_tree_log_fields(context, step),
                    **_consume_prompt_breakdown(context),
                    **_recording_correlation_fields(recording_attempt_id, interpretation_session_id),
                )

                # actual_model is the response's model normalized by _normalize_llm_model.
                # It's only None if response.model AND model_name were both falsy (broken
                # config). The llm_config.model_name fallback satisfies mypy and is a no-op
                # safety net — it matches the value already fed to _normalize_llm_model.
                enrich_llm_span = functools.partial(
                    _enrich_llm_span,
                    _llm_span,
                    model=actual_model or llm_config.model_name,
                    prompt_name=prompt_name,
                    prompt_tokens=int(prompt_tokens or 0),
                    completion_tokens=int(completion_tokens or 0),
                    reasoning_tokens=int(reasoning_tokens or 0),
                    cached_tokens=int(cached_tokens or 0),
                    latency_ms=int(duration_seconds * 1000),
                    llm_cost=float(llm_cost or 0.0),
                    image_tokens=int(image_tokens or 0),
                    image_cost=float(image_cost or 0.0),
                    image_count=int(image_count or 0),
                    recording_attempt_id=recording_attempt_id,
                    interpretation_session_id=interpretation_session_id,
                )
                enrich_llm_span(mark_completed=False)

                if raw_response:
                    content = response.choices[0].message.content if response.choices else None
                    parsed_response = content or ""
                else:
                    try:
                        parsed_response = parse_api_response(
                            response, llm_config.add_assistant_prefix, force_dict, prompt_name
                        )
                    except BaseLLMError as e:
                        _llm_span.set_attribute("status", "error")
                        e.llm_key = llm_key
                        e.prompt_name = prompt_name
                        raise
                parsed_response_json = json.dumps(parsed_response, indent=2)
                if should_persist_llm_artifacts:
                    if _should_bundle:
                        _bundle_parsed = parsed_response_json.encode("utf-8")
                    else:
                        artifacts.append(
                            await app.ARTIFACT_MANAGER.prepare_llm_artifact(
                                data=parsed_response_json.encode("utf-8"),
                                artifact_type=ArtifactType.LLM_RESPONSE_PARSED,
                                **artifact_targets,
                            )
                        )

                rendered_response_json = None
                if context and len(context.hashed_href_map) > 0:
                    llm_content = json.dumps(parsed_response)
                    rendered_content = _render_hashed_href_map(llm_content, context.hashed_href_map)
                    parsed_response = loads_with_repair(rendered_content)
                    rendered_response_json = json.dumps(parsed_response, indent=2)
                    if should_persist_llm_artifacts:
                        if _should_bundle:
                            _bundle_rendered = rendered_response_json.encode("utf-8")
                        else:
                            artifacts.append(
                                await app.ARTIFACT_MANAGER.prepare_llm_artifact(
                                    data=rendered_response_json.encode("utf-8"),
                                    artifact_type=ArtifactType.LLM_RESPONSE_RENDERED,
                                    **artifact_targets,
                                )
                            )

                enrich_llm_span()

                if step and is_speculative_step and not secret_lookup_failed:
                    step.speculative_llm_metadata = SpeculativeLLMMetadata(
                        prompt=llm_prompt_value,
                        llm_request_json=llm_request_json,
                        llm_response_json=llm_response_json,
                        parsed_response_json=parsed_response_json,
                        rendered_response_json=rendered_response_json,
                    )

                return parsed_response
            finally:
                # Post-response artifact persistence cluster. bulk_create_artifacts
                # does the S3 uploads + DB rows for every LLM artifact queued during
                # this request; the bundled-path archive accumulate is fast in-memory.
                _tracer = otel_trace.get_tracer("skyvern")
                with traced_span(_tracer, "skyvern.llm.artifact.post_response") as _post_span:
                    apply_context_attrs(_post_span)
                    _post_span.set_attribute("bundled", bool(_should_bundle))
                    # Count underlying artifacts (main + screenshots per request), not request wrappers.
                    _post_span.set_attribute(
                        "artifact_count", sum(len(a.artifacts) for a in artifacts if a is not None)
                    )
                    try:
                        await app.ARTIFACT_MANAGER.bulk_create_artifacts(artifacts)
                    except Exception:
                        LOG.error("Failed to persist artifacts", exc_info=True)
                    if _should_bundle and should_persist_llm_artifacts and step:
                        _ctx = skyvern_context.current()
                        app.ARTIFACT_MANAGER.accumulate_llm_call_to_archive(
                            step=step,
                            workflow_run_id=_ctx.workflow_run_id if _ctx else None,
                            workflow_run_block_id=_ctx.parent_workflow_run_block_id if _ctx else None,
                            run_id=_ctx.run_id if _ctx else None,
                            hashed_href_map=_bundle_hashed_href_map,
                            prompt=_bundle_prompt,
                            request=_bundle_request,
                            response=_bundle_response,
                            parsed_response=_bundle_parsed,
                            rendered_response=_bundle_rendered,
                        )

        llm_api_handler.llm_key = llm_key  # type: ignore[attr-defined]
        if should_cache_handler:
            LLMAPIHandlerFactory._handler_cache[llm_key] = (llm_config, llm_api_handler)
        return llm_api_handler

    @staticmethod
    def _apply_pinned_parameters(parameters: dict[str, Any], llm_config: LLMConfig | LLMRouterConfig) -> None:
        if not llm_config.pin_reasoning_effort:
            return
        effort = parameters.get("reasoning_effort")
        parameters["reasoning_effort"] = (
            {**effort, "effort": llm_config.reasoning_effort}
            if isinstance(effort, dict)
            else llm_config.reasoning_effort
        )
        required = LLMAPIHandlerFactory.get_api_parameters(llm_config).get("allowed_openai_params", [])
        if required:
            if llm_config.temperature is None:
                parameters.pop("temperature", None)
            parameters["allowed_openai_params"] = list(
                dict.fromkeys([*(parameters.get("allowed_openai_params") or []), *required])
            )

    @staticmethod
    def get_api_parameters(llm_config: LLMConfig | LLMRouterConfig, prompt_name: str | None = None) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if not llm_config.model_name.startswith(("ollama/", "ollama_chat/")):
            # OLLAMA does not support max_completion_tokens
            if llm_config.max_completion_tokens is not None:
                params["max_completion_tokens"] = llm_config.max_completion_tokens
            elif llm_config.max_tokens is not None:
                params["max_tokens"] = llm_config.max_tokens

        if llm_config.temperature is not None:
            params["temperature"] = llm_config.temperature

        if llm_config.reasoning_effort is not None:
            params["reasoning_effort"] = llm_config.reasoning_effort

            # LiteLLM's chat parameter filters omit GPT-6 reasoning_effort and Azure
            # service_tier, even when the model explicitly opts into Responses.
            models = (
                [deployment.litellm_params.get("model", "") for deployment in _dispatchable_deployments(llm_config)]
                if isinstance(llm_config, LLMRouterConfig)
                else [llm_config.model_name]
            )
            if models and all(model.startswith(("openai/responses/", "azure/responses/")) for model in models):
                params["allowed_openai_params"] = ["reasoning_effort", "service_tier"]

        # Direct (non-router) Gemini configs carry safety_settings at the request level.
        # Router configs inject per-deployment at build time (see _inject_gemini_safety_settings)
        # so the param never rides along to a non-Gemini fallback deployment, which would 400 on
        # the unknown `safety_settings` param and break the fallback hop. SKY-11766.
        if not isinstance(llm_config, LLMRouterConfig) and "gemini" in llm_config.model_name.lower():
            params["safety_settings"] = GEMINI_SAFETY_SETTINGS

        if prompt_name in PROMPT_NAMES_WITHOUT_AUTOMATIC_CACHE and takes_openai_cache_marks(llm_config):
            params["extra_body"] = {"prompt_cache_options": {"mode": "explicit"}}

        return params

    @classmethod
    def register_custom_handler(cls, llm_key: str, handler: LLMAPIHandler) -> None:
        if llm_key in cls._custom_handlers:
            raise DuplicateCustomLLMProviderError(llm_key)
        cls._custom_handlers[llm_key] = handler

    @classmethod
    def set_thinking_budget_settings(cls, settings: dict[str, int] | None) -> None:
        """Set thinking budget optimization settings for the current task/workflow."""
        _THINKING_BUDGET_SETTINGS.set(settings)
        if settings:
            LOG.info("Thinking budget optimization settings applied", settings=settings)

    @staticmethod
    def begin_run_settings() -> tuple[Token[Any], ...]:
        """Start a run with no thinking budget, prompt caching or Gemini 3 effort settings; see end_run_settings."""
        return (
            _THINKING_BUDGET_SETTINGS.set(None),
            _PROMPT_CACHING_SETTINGS.set(None),
            _GEMINI_3_REASONING_EFFORT_OVERRIDE.set(None),
        )

    @staticmethod
    def end_run_settings(tokens: tuple[Token[Any], ...]) -> None:
        """Drop the run's settings, restoring those of any run that encloses it on the same task."""
        thinking_budget, prompt_caching, gemini_3_effort = tokens
        _GEMINI_3_REASONING_EFFORT_OVERRIDE.reset(gemini_3_effort)
        _PROMPT_CACHING_SETTINGS.reset(prompt_caching)
        _THINKING_BUDGET_SETTINGS.reset(thinking_budget)

    @staticmethod
    def thinking_budget_settings() -> dict[str, int] | None:
        """The current run's thinking budget settings, if any were set."""
        return _THINKING_BUDGET_SETTINGS.get()

    @staticmethod
    def gemini_3_reasoning_effort_override() -> str | None:
        """The current run's Gemini 3 reasoning_effort override, if one was set."""
        return _GEMINI_3_REASONING_EFFORT_OVERRIDE.get()

    @staticmethod
    def prompt_caching_settings() -> dict[str, bool] | None:
        """The current run's prompt caching settings, if any were set."""
        return _PROMPT_CACHING_SETTINGS.get()

    @classmethod
    def set_prompt_caching_settings(cls, settings: dict[str, bool] | None) -> None:
        """Set prompt caching optimization settings for the current task/workflow."""
        _PROMPT_CACHING_SETTINGS.set(settings)
        if settings:
            LOG.info("Prompt caching optimization settings applied", settings=settings)

    @classmethod
    def set_gemini_3_reasoning_effort_override(cls, value: str | None) -> None:
        """Set the Gemini 3 reasoning_effort override for the current task/workflow.

        Valid values: "minimal", "low", "medium", "high" — or None to clear.
        Whitespace and case are normalized. Invalid values are coerced to None
        and logged.
        """
        if not value:
            _GEMINI_3_REASONING_EFFORT_OVERRIDE.set(None)
            return
        normalized = value.strip().lower() if isinstance(value, str) else None
        if normalized not in VALID_GEMINI_3_REASONING_EFFORTS:
            LOG.warning(
                "Invalid Gemini 3 reasoning_effort override; clearing",
                value=value,
                valid_values=list(VALID_GEMINI_3_REASONING_EFFORTS),
            )
            _GEMINI_3_REASONING_EFFORT_OVERRIDE.set(None)
            return
        _GEMINI_3_REASONING_EFFORT_OVERRIDE.set(normalized)
        LOG.info("Gemini 3 reasoning_effort override applied", value=normalized)


def _custom_key_belongs_to_run_org(llm_key: str, organization_id: str | None) -> bool:
    if organization_id is None:
        return False
    custom_llm_id = llm_key.removeprefix(CUSTOM_LLM_KEY_PREFIX)
    return is_custom_llm_owned_by_organization(custom_llm_id, organization_id)


def _blocked_custom_llm_handler(llm_key: str) -> LLMAPIHandler:
    async def blocked_custom_llm_handler(*args: Any, **kwargs: Any) -> Any:
        raise CustomLLMNeedsResaveError(llm_key)

    blocked_custom_llm_handler.llm_key = llm_key  # type: ignore[attr-defined]
    return blocked_custom_llm_handler


def _resolve_org_default_llm_handler(
    llm_key: str,
    organization_id: str | None,
    fallback: LLMAPIHandler,
) -> LLMAPIHandler:
    # Callers resolve the org default before applying an explicit model, so a blocked default
    # fails only if it is actually called.
    if is_custom_llm_key(llm_key) and is_custom_llm_blocked(llm_key, organization_id):
        return _blocked_custom_llm_handler(llm_key)
    try:
        if is_custom_llm_key(llm_key) and not _custom_key_belongs_to_run_org(llm_key, organization_id):
            LOG.warning(
                "Organization default LLM key is not owned by the run's organization, using default",
                llm_key=llm_key,
                organization_id=organization_id,
            )
            return fallback
        if not LLMConfigRegistry.is_registered(llm_key):
            raise InvalidLLMConfigError(llm_key)
        if LLMConfigRegistry.is_us_only(llm_key):
            llm_key = LLMAPIHandlerFactory.resolve_non_flex_llm_key_for_manual_run(llm_key) or llm_key
        return LLMAPIHandlerFactory.get_llm_api_handler(llm_key)
    except Exception:
        LOG.warning(
            "Failed to resolve organization default LLM API handler, using default",
            llm_key=llm_key,
            exc_info=True,
        )
        return fallback


def _get_org_aware_llm_api_handler(
    llm_key: str | None,
    organization_id: str | None,
    default: LLMAPIHandler | None,
    platform_fallback: LLMAPIHandler,
) -> LLMAPIHandler:
    fallback = default or platform_fallback
    llm_key = llm_key or run_us_only_llm_key()
    if not llm_key:
        return fallback
    return _resolve_org_default_llm_handler(llm_key, organization_id, fallback)


def get_org_aware_secondary_llm_api_handler(default: LLMAPIHandler | None = None) -> LLMAPIHandler:
    context = skyvern_context.current()
    return _get_org_aware_llm_api_handler(
        context.org_default_secondary_llm_key if context is not None else None,
        context.organization_id if context is not None else None,
        default,
        app.SECONDARY_LLM_API_HANDLER,
    )


def get_org_aware_primary_llm_api_handler(default: LLMAPIHandler | None = None) -> LLMAPIHandler:
    context = skyvern_context.current()
    return _get_org_aware_llm_api_handler(
        context.org_default_llm_key if context is not None else None,
        context.organization_id if context is not None else None,
        default,
        app.LLM_API_HANDLER,
    )


DOCUMENT_READER_MODEL_NAME = "claude-haiku-5-5"


def get_org_aware_document_reader_llm_api_handler(default: LLMAPIHandler) -> LLMAPIHandler:
    """Claude Haiku 5.5 when its route is registered, unless an org default or the run's own model applies.
    A US-only org default keeps Haiku, on its US-only route."""
    context = skyvern_context.current()
    us_only = run_us_only_llm_key()
    if context is not None and (
        context.run_llm_override_applied
        or (not us_only and (context.org_default_llm_key or context.org_default_secondary_llm_key))
    ):
        return default
    mapping = SettingsManager.get_settings().get_model_name_to_llm_key()
    llm_key = mapping.get(DOCUMENT_READER_MODEL_NAME, {}).get("llm_key")
    if llm_key and us_only:
        llm_key = us_only_twin(llm_key)
    if not llm_key or not LLMConfigRegistry.is_registered(llm_key):
        return default
    return LLMAPIHandlerFactory.get_llm_api_handler(llm_key)


# Pruning half the image window at once keeps the cached prefix intact for that many steps between misses.
ANTHROPIC_HISTORY_IMAGE_PRUNE_BATCH = MAX_IMAGE_BLOCKS // 2


def _mark_rolling_cache_breakpoint(messages: list[dict[str, Any]]) -> None:
    # Each step resends the whole conversation, so a breakpoint on the newest block lets the next step read
    # everything before it from the cache. Messages that already carry markers are left to their own placement.
    if not messages or any(
        isinstance(block, dict) and "cache_control" in block
        for message in messages
        if isinstance(message.get("content"), list)
        for block in message["content"]
    ):
        return
    content = messages[-1].get("content")
    if isinstance(content, str) and content:
        messages[-1]["content"] = [{"type": "text", "text": content, "cache_control": {"type": "ephemeral"}}]
    elif isinstance(content, list) and content and isinstance(content[-1], dict):
        content[-1]["cache_control"] = {"type": "ephemeral"}


class LLMCaller:
    """
    An LLMCaller instance defines the LLM configs and keeps the chat history if needed.

    A couple of things to keep in mind:
    - LLMCaller should be compatible with litellm interface
    - LLMCaller should also support models that are not supported by litellm
    """

    def __init__(
        self,
        llm_key: str,
        screenshot_scaling_enabled: bool = False,
        base_parameters: dict[str, Any] | None = None,
        *,
        use_anthropic_client: bool = False,
    ):
        self.original_llm_key = llm_key
        self.llm_key = llm_key
        self.llm_config = LLMConfigRegistry.get_config(llm_key)
        self.base_parameters = base_parameters
        self.message_history: list[dict[str, Any]] = []
        self.current_tool_results: list[dict[str, Any]] = []
        self.screenshot_scaling_enabled = screenshot_scaling_enabled
        self.browser_window_dimension = Resolution(width=settings.BROWSER_WIDTH, height=settings.BROWSER_HEIGHT)
        self.screenshot_resize_target_dimension = self.browser_window_dimension
        if screenshot_scaling_enabled:
            self.screenshot_resize_target_dimension = get_resize_target_dimension(self.browser_window_dimension)

        self.openai_client = None
        self._supports_tool_choice: bool | None = None
        self._warned_unsupported_tool_choice = False
        openrouter_model_name = LLMAPIHandlerFactory._openrouter_model_name(self.llm_key, self.llm_config)
        self._custom_openrouter = bool(openrouter_model_name and is_custom_llm_key(self.original_llm_key))
        # _openrouter_model_name only recognises the LLMConfig shape, so only that shape has its
        # llm_key rewritten to the bare model id. A router config whose deployments are
        # openrouter/ models keeps its group name here, and so logs under a different key.
        if openrouter_model_name and isinstance(self.llm_config, LLMConfig):
            self.llm_key = openrouter_model_name.replace("openrouter/", "")
            if not self._custom_openrouter:
                litellm_params = self.llm_config.litellm_params or {}
                self.openai_client = AsyncOpenAI(
                    api_key=litellm_params.get("api_key") or settings.OPENROUTER_API_KEY,
                    base_url=litellm_params.get("api_base") or settings.OPENROUTER_API_BASE,
                    http_client=ForgeAsyncHttpxClientWrapper(),
                )
        elif self.llm_key == "OPENAI_COMPATIBLE" and LLMAPIHandlerFactory.is_github_copilot_endpoint():
            # For GitHub Copilot, use the actual model name from OPENAI_COMPATIBLE_MODEL_NAME
            self.llm_key = settings.OPENAI_COMPATIBLE_MODEL_NAME or self.llm_key
            self.openai_client = AsyncOpenAI(
                api_key=settings.OPENAI_COMPATIBLE_API_KEY,
                base_url=settings.OPENAI_COMPATIBLE_API_BASE,
                http_client=ForgeAsyncHttpxClientWrapper(),
            )

        # Router configs (fallback/flex groups) can't be dispatched as a single litellm model;
        # build the shared litellm.Router once so call() can route through it. Direct configs
        # leave this None and take the single-model acompletion path unchanged.
        self._router: litellm.Router | None = None
        self._router_model_group: str | None = None
        if isinstance(self.llm_config, LLMRouterConfig):
            self._router = _get_or_build_cached_router(self.original_llm_key, self.llm_config)
            self._router_model_group = self.llm_config.main_model_group
        self._uses_anthropic_client = use_anthropic_client and self._router is None and "ANTHROPIC" in self.llm_key

    def add_tool_result(self, tool_result: dict[str, Any]) -> None:
        self.current_tool_results.append(tool_result)

    def clear_tool_results(self) -> None:
        self.current_tool_results = []

    def uses_openai_responses_bridge(self) -> bool:
        """Whether THIS caller's calls actually go through litellm's chat->responses bridge. The
        raw AsyncOpenAI/openrouter dispatch branches never bridge, whatever the model is named --
        a dict reasoning_effort there is a schema violation on every call."""
        if self.openai_client is not None or self._custom_openrouter:
            return False
        # Custom/BYO keys (openrouter or openai-compatible) point litellm at an arbitrary api_base
        # that is not guaranteed to implement /v1/responses, whatever the model is named.
        if is_custom_llm_key(self.original_llm_key):
            return False
        # Same risk for any built-in openai-provider config with an explicit api_base (e.g. the
        # OPENAI_COMPATIBLE registration, whose key name is configurable): only real OpenAI and
        # Azure endpoints are known to serve the bridge.
        litellm_params = getattr(self.llm_config, "litellm_params", None)
        if isinstance(self.llm_config, LLMConfig) and litellm_params is not None:
            if _endpoint_cannot_serve_responses_api(self.llm_config.model_name, litellm_params.get("api_base")):
                return False
        # A router config carries its api_base per deployment rather than on the config, so the
        # same test has to run over the deployments it can dispatch to. One that cannot serve the
        # bridge is enough to deny: the router picks the deployment, this call cannot.
        if isinstance(self.llm_config, LLMRouterConfig) and any(
            _endpoint_cannot_serve_responses_api(
                deployment.litellm_params.get("model"), deployment.litellm_params.get("api_base")
            )
            for deployment in _dispatchable_deployments(self.llm_config)
        ):
            return False
        return LLMAPIHandlerFactory.uses_openai_responses_bridge(self.llm_config)

    def supports_tool_choice(self) -> bool:
        """Whether the resolved model can be sent a ``tool_choice`` parameter.

        Default-deny: an unrecognized model answers False. Router configs answer for their
        deployments rather than the group name — litellm knows nothing about a router group, so
        asking about ``model_name`` would deny every router config.
        """
        if self._supports_tool_choice is not None:
            return self._supports_tool_choice
        self._supports_tool_choice = self._resolve_tool_choice_support()
        return self._supports_tool_choice

    def _resolve_tool_choice_support(self) -> bool:
        # Mirrors the branch order in _dispatch_llm_call. These paths build their provider kwargs
        # from an explicit allowlist with no tool_choice entry, so the parameter cannot reach the
        # provider however the model is set.
        if self.openai_client is not None or self._custom_openrouter:
            return False
        try:
            if isinstance(self.llm_config, LLMRouterConfig):
                deployments = _dispatchable_deployments(self.llm_config)
                if not deployments:
                    return False
                return all(
                    supports_tool_choice(model=str(deployment.litellm_params.get("model") or ""))
                    for deployment in deployments
                )
            # Router configs reach the provider through litellm.Router and never these branches, so
            # this check has to sit below the router case exactly as it does in dispatch.
            if self._uses_anthropic_client or "UI_TARS" in (self.llm_key or ""):
                return False
            return supports_tool_choice(model=self.llm_config.model_name)
        except Exception:
            LOG.debug("Failed to resolve tool_choice support", llm_key=self.llm_key, exc_info=True)
            return False

    def emit_retry_chain_exhausted(self, error: BaseException, prompt_name: str | None) -> None:
        emit_llm_retry_chain_exhausted(
            llm_key=self.llm_key,
            error=error,
            model=self.llm_config.model_name,
            prompt_name=prompt_name,
            llm_config=self.llm_config,
        )

    @traced(name=LLM_REQUEST_SPAN_NAME)
    @_withholds_document_provider_text
    async def call(
        self,
        prompt: str | None = None,
        prompt_name: str | None = None,
        step: Step | None = None,
        task_v2: TaskV2 | None = None,
        thought: Thought | None = None,
        ai_suggestion: AISuggestion | None = None,
        workflow_run_block_id: str | None = None,
        screenshots: list[bytes] | None = None,
        parameters: dict[str, Any] | None = None,
        organization_id: str | None = None,
        tools: list | None = None,
        use_message_history: bool = False,
        raw_response: bool = False,
        window_dimension: Resolution | None = None,
        force_dict: bool = True,
        system_prompt: str | None = None,
        recording_attempt_id: str | None = None,
        interpretation_session_id: str | None = None,
        # True when the caller re-issues this same request on failure; it then emits the
        # exhaustion receipt itself (emit_retry_chain_exhausted) once it gives up.
        caller_owns_exhaustion_receipt: bool = False,
        **extra_parameters: Any,
    ) -> dict[str, Any] | Any:
        require_us_only_route(self.original_llm_key)
        _assert_step_thought_block_exclusive(step, thought, workflow_run_block_id)
        start_time = time.perf_counter()
        _llm_span = otel_trace.get_current_span()
        _llm_span.set_attribute("llm_key", self.llm_key)
        openrouter_model_name = LLMAPIHandlerFactory._openrouter_model_name(self.original_llm_key, self.llm_config)
        _llm_span.set_attribute("llm_model", openrouter_model_name or self.llm_config.model_name)
        _llm_span.set_attribute("prompt_name", prompt_name or "<unknown>")
        # handler_type distinguishes the three LLM entry points that share
        # the skyvern.llm.request span name. Dashboards filter on this attr.
        _llm_span.set_attribute("handler_type", "direct_call")
        active_parameters = dict(self.base_parameters or {})
        if parameters is None:
            parameters = LLMAPIHandlerFactory.get_api_parameters(self.llm_config, prompt_name)

        active_parameters.update(parameters)
        if extra_parameters:
            active_parameters.update(extra_parameters)
        # Router configs carry per-deployment litellm_params inside the Router, not on the config.
        if not isinstance(self.llm_config, LLMRouterConfig) and self.llm_config.litellm_params:
            active_parameters.update(self.llm_config.litellm_params)
        LLMAPIHandlerFactory._apply_pinned_parameters(active_parameters, self.llm_config)
        if "tool_choice" in active_parameters and not self.supports_tool_choice():
            # Forwarding it to a provider that rejects it is the one way this parameter breaks a
            # call rather than merely failing to help, so drop it here instead of at each caller.
            unsupported_tool_choice = active_parameters.pop("tool_choice")
            if not self._warned_unsupported_tool_choice:
                self._warned_unsupported_tool_choice = True
                LOG.warning(
                    "Dropping tool_choice the resolved model does not support",
                    llm_key=self.llm_key,
                    model=self.llm_config.model_name,
                    tool_choice=unsupported_tool_choice,
                )

        context = skyvern_context.current()
        looked_up_secret_values = _current_secret_values_for_redaction()
        secret_lookup_failed = looked_up_secret_values is None
        secret_values = looked_up_secret_values or set()
        placeholder_ids = _current_placeholder_ids_for_redaction()
        original_prompt = prompt
        prompt = _redact_prompt_text(prompt, secret_values, placeholder_ids)
        is_speculative_step = step.is_speculative if step else False
        should_persist_llm_artifacts, artifact_targets = _get_artifact_targets_and_persist_flag(
            step, is_speculative_step, task_v2, thought, ai_suggestion
        )
        should_persist_llm_artifacts = should_persist_llm_artifacts and not secret_lookup_failed
        if secret_lookup_failed and step and is_speculative_step:
            # A stash left by an earlier call on this step must not be stored as this call's record.
            step.speculative_llm_metadata = None
        _should_bundle = step is not None and not is_speculative_step and context is not None

        artifacts: list[BulkArtifactCreationRequest | None] = []
        _bundle_hashed_href_map: bytes | None = None
        _bundle_prompt: bytes | None = None
        _bundle_request: bytes | None = None
        _bundle_response: bytes | None = None
        _bundle_parsed: bytes | None = None
        _bundle_rendered: bytes | None = None
        try:
            if context and context.hashed_href_map and should_persist_llm_artifacts:
                if _should_bundle:
                    _bundle_hashed_href_map = json.dumps(context.hashed_href_map, indent=2).encode("utf-8")
                else:
                    await _log_hashed_href_map_artifacts_if_needed(
                        artifacts,
                        context,
                        step,
                        task_v2,
                        thought,
                        ai_suggestion,
                        is_speculative_step=is_speculative_step,
                    )

            if screenshots and self.screenshot_scaling_enabled:
                target_dimension = self.get_screenshot_resize_target_dimension(window_dimension)
                if window_dimension and window_dimension != self.browser_window_dimension and tools:
                    # THIS situation only applies to Anthropic CUA
                    LOG.info(
                        "Window dimension is different from the default browser window dimension when making LLM call",
                        window_dimension=window_dimension,
                        browser_window_dimension=self.browser_window_dimension,
                    )
                    # update the tools to use the new target dimension
                    for tool in tools:
                        if "display_height_px" in tool:
                            tool["display_height_px"] = target_dimension["height"]
                        if "display_width_px" in tool:
                            tool["display_width_px"] = target_dimension["width"]
                _tracer = otel_trace.get_tracer("skyvern")
                with traced_span(_tracer, "skyvern.llm.screenshot_resize") as _resize_span:
                    apply_context_attrs(_resize_span)
                    _resize_span.set_attribute("input_count", len(screenshots))
                    _resize_span.set_attribute("input_bytes", sum(len(s) for s in screenshots))
                    _resize_span.set_attribute("target_width", target_dimension["width"])
                    _resize_span.set_attribute("target_height", target_dimension["height"])
                    screenshots = resize_screenshots(screenshots, target_dimension)
                    _resize_span.set_attribute("output_bytes", sum(len(s) for s in screenshots))

            llm_prompt_value = prompt or ""
            # Pre-request artifact persistence cluster. Covers prompt + screenshot
            # staging before the LLM call. The hot cost is inside the non-bundled
            # branch (prepare_llm_artifact → S3 upload).
            _tracer = otel_trace.get_tracer("skyvern")
            with traced_span(_tracer, "skyvern.llm.artifact.pre_request") as _pre_span:
                apply_context_attrs(_pre_span)
                _pre_span.set_attribute("bundled", bool(_should_bundle))
                _pre_span.set_attribute("persist", bool(prompt and should_persist_llm_artifacts))
                if prompt and should_persist_llm_artifacts:
                    if _should_bundle:
                        _bundle_prompt = prompt.encode("utf-8")
                        if screenshots and step:
                            app.ARTIFACT_MANAGER.accumulate_screenshot_to_step_archive(
                                step=step,
                                screenshots=screenshots,
                                artifact_type=ArtifactType.SCREENSHOT_LLM,
                            )
                    else:
                        artifacts.append(
                            await app.ARTIFACT_MANAGER.prepare_llm_artifact(
                                data=prompt.encode("utf-8"),
                                artifact_type=ArtifactType.LLM_PROMPT,
                                screenshots=screenshots,
                                **artifact_targets,
                            )
                        )

            screenshots = _llm_screenshots_for_call(screenshots, self.llm_config, context, prompt_name, step)
            llm_screenshots_enabled = _llm_screenshots_enabled_metric(self.llm_config, context, prompt_name, step)
            _set_llm_context_attrs(_llm_span, screenshots=screenshots, is_speculative_step=is_speculative_step)

            message_pattern = "openai"
            # Only the native Anthropic client takes Anthropic image blocks. LiteLLM rejects them
            # for both direct Claude keys and router keys.
            if self._uses_anthropic_client:
                message_pattern = "anthropic"

            if use_message_history:
                image_prune_batch = ANTHROPIC_HISTORY_IMAGE_PRUNE_BATCH if message_pattern == "anthropic" else 1
                redacted_message_history = _redact_message_text_content(
                    self.message_history, secret_values, placeholder_ids
                )
                messages = await llm_messages_builder_with_history(
                    prompt,
                    screenshots,
                    redacted_message_history,
                    message_pattern=message_pattern,
                    image_prune_batch=image_prune_batch,
                )
                message_history_after_success = await llm_messages_builder_with_history(
                    original_prompt,
                    screenshots,
                    self.message_history,
                    message_pattern=message_pattern,
                    image_prune_batch=image_prune_batch,
                )
                if message_pattern == "anthropic":
                    _mark_rolling_cache_breakpoint(messages)
            else:
                messages = await llm_messages_builder_with_history(
                    prompt,
                    screenshots,
                    message_pattern=message_pattern,
                )
                message_history_after_success = None
            llm_request_payload = {
                "model": self.llm_key if openrouter_model_name and self.openai_client else self.llm_config.model_name,
                "messages": messages,
                **({"tools": tools} if tools else {}),
                # we're not using active_parameters here because it may contain sensitive information
                **parameters,
            }
            llm_request_json = json.dumps(llm_request_payload)
            if should_persist_llm_artifacts:
                if _should_bundle:
                    _bundle_request = llm_request_json.encode("utf-8")
                else:
                    artifacts.append(
                        await app.ARTIFACT_MANAGER.prepare_llm_artifact(
                            data=llm_request_json.encode("utf-8"),
                            artifact_type=ArtifactType.LLM_REQUEST,
                            **artifact_targets,
                        )
                    )

            t_llm_request = time.perf_counter()
            llm_duration_seconds = 0.0
            refused_call_stats: LLMCallStats | None = None
            truncated_call_stats: LLMCallStats | None = None
            try:
                # `timeout` may already live in active_parameters via litellm_params (flex configs
                # carry their own); passing it explicitly too collides on kwarg unpacking.
                response = await self._dispatch_llm_call(
                    messages=messages,
                    tools=tools,
                    prompt_name=prompt_name,
                    **active_parameters,
                )
                if _response_finish_reason(response) == "content_filter":
                    response, refused_call_stats = await self._retry_refused_call_on_fallback(
                        response, messages, tools, active_parameters, prompt_name
                    )
                if isinstance(response, ModelResponse) and is_truncated_response(response):
                    response, truncated_call_stats = await self._retry_truncated_call_with_less_reasoning(
                        response, messages, tools, active_parameters, prompt_name
                    )
                llm_duration_seconds = time.perf_counter() - t_llm_request
                if use_message_history and message_history_after_success is not None:
                    # only update message_history when the request is successful
                    self.message_history = message_history_after_success
            # Error paths only set status=error, not token/cost attrs via
            # _enrich_llm_span — no response object exists so there's nothing to report.
            except litellm.exceptions.ContextWindowExceededError as e:
                _llm_span.set_attribute("status", "context_exceeded")
                _log_llm_error(
                    "Context window exceeded",
                    e,
                    prompt_name,
                    llm_key=self.llm_key,
                    model=self.llm_config.model_name,
                )
                raise SkyvernContextWindowExceededError(model=self.llm_config.model_name) from e
            except litellm.exceptions.RateLimitError as e:
                # Rate limits are transient, and this path no longer leans on SDK-level retries, so
                # the step-level retry (bounded by max_retries_per_step) is what absorbs them.
                _llm_span.set_attribute("status", "rate_limited")
                LOG.warning("LLM request rate limited", llm_key=self.llm_key)
                if not caller_owns_exhaustion_receipt:
                    self.emit_retry_chain_exhausted(e, prompt_name)
                raise LLMProviderErrorRetryableTask(self.llm_key, cause=e) from e
            except litellm.exceptions.APIError as e:
                _llm_span.set_attribute("status", "error")
                if not caller_owns_exhaustion_receipt:
                    self.emit_retry_chain_exhausted(e, prompt_name)
                raise LLMProviderErrorRetryableTask(self.llm_key, cause=e) from e
            except CancelledError:
                # A cancellation here means the run is being stopped (elapsed-time timeout / user
                # cancel) or a speculative step was intentionally cancelled. Either way it must
                # propagate so the stop actually halts the run; never convert it to a provider error.
                t_llm_cancelled = time.perf_counter()
                _llm_span.set_attribute("status", "cancelled")
                if is_speculative_step:
                    LOG.debug(
                        "LLM request cancelled (speculative step)",
                        llm_key=self.llm_key,
                        model=self.llm_config.model_name,
                        duration=t_llm_cancelled - t_llm_request,
                    )
                else:
                    LOG.warning(
                        "LLM request cancelled",
                        llm_key=self.llm_key,
                        model=self.llm_config.model_name,
                        duration=t_llm_cancelled - t_llm_request,
                    )
                raise
            except RateLimitError as e:
                _llm_span.set_attribute("status", "rate_limited")
                LOG.warning("LLM request rate limited", llm_key=self.llm_key)
                if not caller_owns_exhaustion_receipt:
                    self.emit_retry_chain_exhausted(e, prompt_name)
                raise LLMProviderErrorRetryableTask(self.llm_key, cause=e) from e
            except APIError as e:
                _llm_span.set_attribute("status", "error")
                if not caller_owns_exhaustion_receipt:
                    self.emit_retry_chain_exhausted(e, prompt_name)
                raise LLMProviderErrorRetryableTask(self.llm_key, cause=e) from e
            except JSONDecodeError as e:
                # A dead upstream can answer HTTP 200 with an empty or truncated body, which fails
                # parsing after the status check; that is a transient fault, not a bad request.
                _llm_span.set_attribute("status", "error")
                LOG.warning(
                    "LLM response body was not parseable JSON",
                    llm_key=self.llm_key,
                    model=self.llm_config.model_name,
                    body_length=_json_error_body_length(e),
                    error=str(e),
                )
                if not caller_owns_exhaustion_receipt:
                    self.emit_retry_chain_exhausted(e, prompt_name)
                raise LLMProviderErrorRetryableTask(self.llm_key, cause=e) from e
            except LLMContentFilteredError:
                _llm_span.set_attribute("status", "error")
                raise
            except LLMProviderError as e:
                # Already classified (retryable or not) by the dispatch path; re-wrapping it below
                # would erase that and log it as an unexpected failure.
                _llm_span.set_attribute("status", "error")
                # Only a retryable classification (e.g. the hard-deadline timeout) is provider/router
                # exhaustion; a non-retryable LLMProviderError is a deterministic reject, not exhaustion.
                if isinstance(e, LLMProviderErrorRetryableTask) and not caller_owns_exhaustion_receipt:
                    self.emit_retry_chain_exhausted(e, prompt_name)
                raise
            except Exception as e:
                _llm_span.set_attribute("status", "error")
                _log_llm_error(UNEXPECTED_LLM_ERROR_MESSAGE, e, prompt_name, llm_key=self.llm_key)
                if not caller_owns_exhaustion_receipt:
                    self.emit_retry_chain_exhausted(e, prompt_name)
                raise LLMProviderError(self.llm_key, cause=e) from e

            served_model_group: str | None = None
            if self._router is not None:
                served_model_group = LLMAPIHandlerFactory._served_model_group(self._router, response)
                LLMAPIHandlerFactory._record_served_service_tier(self._router, response)

            call_stats = LLMCallStats()
            try:
                call_stats = await self.get_call_stats(response)
            finally:
                _emit_ember_model_usage_for_response(
                    response,
                    request_model=self.llm_config.model_name,
                    prompt_name=prompt_name,
                    cost=call_stats.llm_cost if call_stats.llm_cost_available else None,
                )
            if refused_call_stats is not None:
                call_stats = _combined_call_stats(call_stats, refused_call_stats)
            if truncated_call_stats is not None:
                call_stats = _combined_call_stats(call_stats, truncated_call_stats)

            llm_response_json = _safe_model_dump_json(response)
            if should_persist_llm_artifacts:
                if _should_bundle:
                    _bundle_response = llm_response_json.encode("utf-8")
                else:
                    artifacts.append(
                        await app.ARTIFACT_MANAGER.prepare_llm_artifact(
                            data=llm_response_json.encode("utf-8"),
                            artifact_type=ArtifactType.LLM_RESPONSE,
                            **artifact_targets,
                        )
                    )

            actual_model = _normalize_llm_model(getattr(response, "model", None) or self.llm_config.model_name)
            if step:
                await app.DATABASE.tasks.update_step(
                    task_id=step.task_id,
                    step_id=step.step_id,
                    organization_id=step.organization_id,
                    incremental_cost=call_stats.llm_cost,
                    incremental_input_tokens=call_stats.input_tokens,
                    incremental_output_tokens=call_stats.output_tokens,
                    incremental_reasoning_tokens=call_stats.reasoning_tokens,
                    incremental_cached_tokens=call_stats.cached_tokens,
                    last_llm_model=actual_model,
                )
                if actual_model is not None:
                    step.last_llm_model = actual_model
            if thought:
                await app.DATABASE.observer.update_thought(
                    thought_id=thought.observer_thought_id,
                    organization_id=thought.organization_id,
                    input_token_count=call_stats.input_tokens,
                    output_token_count=call_stats.output_tokens,
                    reasoning_token_count=call_stats.reasoning_tokens,
                    cached_token_count=call_stats.cached_tokens,
                    thought_cost=call_stats.llm_cost,
                    last_llm_model=actual_model,
                )
            if workflow_run_block_id and call_stats and call_stats.llm_cost is not None:
                # call_stats.llm_cost is None when litellm can't compute cost
                # (volcengine, some OPENAI_COMPATIBLE targets).
                await _persist_block_llm_cost(
                    workflow_run_block_id, organization_id, context, call_stats.llm_cost, prompt_name
                )

            organization_id = organization_id or (
                step.organization_id if step else (thought.organization_id if thought else None)
            )
            # Track LLM API handler duration, token counts, and cost
            duration_seconds = time.perf_counter() - start_time
            image_count, image_tokens, image_cost, image_source = _image_metrics_for_call(
                screenshots, actual_model or self.llm_config.model_name, response
            )
            resolved_provider = _response_provider(response)
            service_tier, service_tier_source = _service_tier_with_provenance(response)
            LOG.info(
                LLM_CALL_DURATION_MESSAGE,
                reasoning_effort=_effective_reasoning_effort(active_parameters),
                llm_key=self.llm_key,
                prompt_name=prompt_name,
                model=_model_log_value("model", self.llm_config.model_name),
                duration_seconds=_generated_log_value("duration_seconds", duration_seconds),
                llm_duration_seconds=_generated_log_value("llm_duration_seconds", llm_duration_seconds),
                step_id=step.step_id if step else None,
                thought_id=thought.observer_thought_id if thought else None,
                organization_id=organization_id,
                workflow_run_id=context.workflow_run_id if context else None,
                task_id=context.task_id if context else None,
                input_tokens=_generated_log_value("input_tokens", call_stats.input_tokens if call_stats else None),
                output_tokens=_generated_log_value("output_tokens", call_stats.output_tokens if call_stats else None),
                reasoning_tokens=_generated_log_value(
                    "reasoning_tokens", call_stats.reasoning_tokens if call_stats else None
                ),
                cached_tokens=_generated_log_value("cached_tokens", call_stats.cached_tokens if call_stats else None),
                cache_creation_tokens=_generated_log_value(
                    "cache_creation_tokens", _cache_creation_tokens(getattr(response, "usage", None))
                ),
                llm_cost=_generated_log_value("llm_cost", call_stats.llm_cost if call_stats else None),
                image_count=_generated_log_value("image_count", image_count if image_count > 0 else None),
                image_tokens=_generated_log_value("image_tokens", image_tokens if image_tokens > 0 else None),
                image_cost=_generated_log_value("image_cost", image_cost if image_cost > 0 else None),
                image_tokens_source=image_source,
                resolved_provider=resolved_provider,
                service_tier=service_tier,
                finish_reason=_response_finish_reason(response),
                # `model` above is the router group, identical for the flex and standard legs;
                # without the served deployment the split between them is invisible.
                served_model_group=_model_log_value("served_model_group", served_model_group),
                **llm_fallback_log_fields(
                    self.llm_config, llm_served_fallback_outcome(self.llm_config, served_model_group)
                ),
                service_tier_source=service_tier_source,
                llm_screenshots_enabled=llm_screenshots_enabled,
                **_slim_log_fields(context, prompt_name),
                **_response_id_log_fields(response),
                **_api_host_log_fields(response),
                **_enrich_tree_log_fields(context, step),
                **_consume_prompt_breakdown(context),
                **_recording_correlation_fields(recording_attempt_id, interpretation_session_id),
            )

            enrich_llm_span = functools.partial(
                _enrich_llm_span,
                _llm_span,
                model=actual_model or self.llm_config.model_name,
                prompt_name=prompt_name or "<unknown>",
                prompt_tokens=int(call_stats.input_tokens or 0),
                completion_tokens=int(call_stats.output_tokens or 0),
                reasoning_tokens=int(call_stats.reasoning_tokens or 0),
                cached_tokens=int(call_stats.cached_tokens or 0),
                latency_ms=int(duration_seconds * 1000),
                llm_cost=float(call_stats.llm_cost or 0.0),
                image_tokens=int(image_tokens or 0),
                image_cost=float(image_cost or 0.0),
                image_count=int(image_count or 0),
                recording_attempt_id=recording_attempt_id,
                interpretation_session_id=interpretation_session_id,
            )
            enrich_llm_span(mark_completed=False)

            # Raw response is used for CUA engine LLM calls.
            if raw_response:
                enrich_llm_span()
                return response.model_dump(exclude_none=True)

            try:
                # LLMCaller never sends an assistant prefill, so there is no opening brace to restore.
                parsed_response = parse_api_response(response, False, force_dict, prompt_name)
            except BaseLLMError as e:
                _llm_span.set_attribute("status", "error")
                e.llm_key = self.llm_key
                e.prompt_name = prompt_name
                raise
            parsed_response_json = json.dumps(parsed_response, indent=2)
            if should_persist_llm_artifacts:
                if _should_bundle:
                    _bundle_parsed = parsed_response_json.encode("utf-8")
                else:
                    artifacts.append(
                        await app.ARTIFACT_MANAGER.prepare_llm_artifact(
                            data=parsed_response_json.encode("utf-8"),
                            artifact_type=ArtifactType.LLM_RESPONSE_PARSED,
                            **artifact_targets,
                        )
                    )

            rendered_response_json = None
            if context and len(context.hashed_href_map) > 0:
                llm_content = json.dumps(parsed_response)
                rendered_content = _render_hashed_href_map(llm_content, context.hashed_href_map)
                parsed_response = loads_with_repair(rendered_content)
                rendered_response_json = json.dumps(parsed_response, indent=2)
                if should_persist_llm_artifacts:
                    if _should_bundle:
                        _bundle_rendered = rendered_response_json.encode("utf-8")
                    else:
                        artifacts.append(
                            await app.ARTIFACT_MANAGER.prepare_llm_artifact(
                                data=rendered_response_json.encode("utf-8"),
                                artifact_type=ArtifactType.LLM_RESPONSE_RENDERED,
                                **artifact_targets,
                            )
                        )

            enrich_llm_span()

            if step and is_speculative_step and not secret_lookup_failed:
                step.speculative_llm_metadata = SpeculativeLLMMetadata(
                    prompt=llm_prompt_value,
                    llm_request_json=llm_request_json,
                    llm_response_json=llm_response_json,
                    parsed_response_json=parsed_response_json,
                    rendered_response_json=rendered_response_json,
                )

            return parsed_response
        finally:
            # Post-response artifact persistence cluster. bulk_create_artifacts does
            # the S3 uploads + DB rows for every LLM artifact queued during this
            # request; the bundled-path archive accumulate is fast in-memory.
            _tracer = otel_trace.get_tracer("skyvern")
            with traced_span(_tracer, "skyvern.llm.artifact.post_response") as _post_span:
                apply_context_attrs(_post_span)
                _post_span.set_attribute("bundled", bool(_should_bundle))
                # Count underlying artifacts (main + screenshots per request), not request wrappers.
                _post_span.set_attribute("artifact_count", sum(len(a.artifacts) for a in artifacts if a is not None))
                try:
                    await app.ARTIFACT_MANAGER.bulk_create_artifacts(artifacts)
                except Exception:
                    LOG.error("Failed to persist artifacts", exc_info=True)
                if _should_bundle and should_persist_llm_artifacts and step:
                    _ctx = skyvern_context.current()
                    app.ARTIFACT_MANAGER.accumulate_llm_call_to_archive(
                        step=step,
                        workflow_run_id=_ctx.workflow_run_id if _ctx else None,
                        workflow_run_block_id=_ctx.parent_workflow_run_block_id if _ctx else None,
                        run_id=_ctx.run_id if _ctx else None,
                        hashed_href_map=_bundle_hashed_href_map,
                        prompt=_bundle_prompt,
                        request=_bundle_request,
                        response=_bundle_response,
                        parsed_response=_bundle_parsed,
                        rendered_response=_bundle_rendered,
                    )

    def get_screenshot_resize_target_dimension(self, window_dimension: Resolution | None) -> Resolution:
        if window_dimension and window_dimension != self.browser_window_dimension:
            return get_resize_target_dimension(window_dimension)
        return self.screenshot_resize_target_dimension

    async def _retry_refused_call_on_fallback(
        self,
        response: ModelResponse | CustomStreamWrapper | AnthropicMessage | UITarsResponse,
        messages: list[dict[str, Any]],
        tools: list | None,
        active_parameters: dict[str, Any],
        prompt_name: str | None,
    ) -> tuple[ModelResponse | CustomStreamWrapper | AnthropicMessage | UITarsResponse, LLMCallStats]:
        """A refusal or content-filter block arrives as a valid response, so the router's exception-driven fallback
        never sees it. Send it once to the route's content-filter group, or else its first fallback group, as a
        failed call would go, and fail if that refuses."""
        refused_on = self.llm_config.model_name
        fallback_group: str | None = None
        if self._router is not None and isinstance(self.llm_config, LLMRouterConfig):
            main_group = self.llm_config.main_model_group
            refused_on = LLMAPIHandlerFactory._served_model_group(self._router, response) or main_group
            content_filter_group = self.llm_config.content_filter_fallback_model_group
            fallbacks = self.llm_config.fallback_model_group
            if content_filter_group not in (None, refused_on):
                fallback_group = content_filter_group
            elif refused_on == main_group and fallbacks:
                fallback_group = fallbacks if isinstance(fallbacks, str) else fallbacks[0]
        refused_stats = await self._log_refused_response(response, prompt_name, refused_on, fallback_group)
        if fallback_group is None:
            raise LLMContentFilteredError(self.llm_key, [refused_on])
        fallback_response = await self._dispatch_llm_call(
            messages=messages,
            tools=tools,
            router_model_group=fallback_group,
            prompt_name=prompt_name,
            **active_parameters,
        )
        if _response_finish_reason(fallback_response) == "content_filter":
            await self._log_refused_response(fallback_response, prompt_name, fallback_group, None)
            raise LLMContentFilteredError(self.llm_key, [refused_on, fallback_group])
        return fallback_response, refused_stats

    async def _retry_truncated_call_with_less_reasoning(
        self,
        response: ModelResponse,
        messages: list[dict[str, Any]],
        tools: list | None,
        active_parameters: dict[str, Any],
        prompt_name: str | None,
    ) -> tuple[ModelResponse | CustomStreamWrapper | AnthropicMessage | UITarsResponse, LLMCallStats | None]:
        """A model that spent its whole completion budget reasoning stops at finish_reason=length with no
        content, which arrives as a valid response the router's exception-driven fallback never sees. Send it
        once more with the declared reasoning budget halved, so the answer has room (SKY-18857). A step retry
        is no substitute: it re-sends the same budget and truncates the same way."""
        retry_parameters = _halved_reasoning_budget_parameters(active_parameters)
        usage = getattr(response, "usage", None)
        usage_detail = getattr(usage, "completion_tokens_details", None)
        LOG.warning(
            "LLM spent its whole completion budget on reasoning and returned no content",
            llm_key=self.llm_key,
            prompt_name=prompt_name,
            model=getattr(response, "model", None) or self.llm_config.model_name,
            prompt_tokens=getattr(usage, "prompt_tokens", None),
            completion_tokens=getattr(usage, "completion_tokens", None),
            reasoning_tokens=getattr(usage_detail, "reasoning_tokens", None),
            # Splits the two labels upstreams give the same answer-less reply, so the share arriving
            # as `stop` is readable without the exception text.
            finish_reason=_response_finish_reason(response),
            # False means the request declared no reasoning budget to lower, so this call fails as it
            # did before. Read with retried_reasoning_budget to tell a recovery from a bare report.
            retried=retry_parameters is not None,
            retried_reasoning_budget=(
                retry_parameters["extra_body"]["reasoning"]["max_tokens"] if retry_parameters else None
            ),
        )
        if retry_parameters is None:
            return response, None
        truncated_stats = await self._log_discarded_response_stats(response, prompt_name)
        return (
            await self._dispatch_llm_call(messages=messages, tools=tools, prompt_name=prompt_name, **retry_parameters),
            truncated_stats,
        )

    async def _log_discarded_response_stats(
        self,
        response: ModelResponse | CustomStreamWrapper | AnthropicMessage | UITarsResponse,
        prompt_name: str | None,
    ) -> LLMCallStats:
        """Usage for a response this call is throwing away; its tokens were still spent and still bill."""
        stats = await self.get_call_stats(response)
        _emit_ember_model_usage_for_response(
            response,
            request_model=self.llm_config.model_name,
            prompt_name=prompt_name,
            cost=stats.llm_cost if stats.llm_cost_available else None,
        )
        return stats

    async def _log_refused_response(
        self,
        response: ModelResponse | CustomStreamWrapper | AnthropicMessage | UITarsResponse,
        prompt_name: str | None,
        refused_on: str,
        fallback_group: str | None,
    ) -> LLMCallStats:
        stats = await self._log_discarded_response_stats(response, prompt_name)
        LOG.warning(
            "LLM response refused or blocked by content filter",
            llm_key=self.llm_key,
            prompt_name=prompt_name,
            filtered_model_group=refused_on,
            fallback_model_group=fallback_group,
            input_tokens=stats.input_tokens,
            output_tokens=stats.output_tokens,
            llm_cost=stats.llm_cost,
        )
        return stats

    @traced(name="skyvern.llm.dispatch", recorded_error=_recorded_dispatch_error)
    async def _dispatch_llm_call(
        self,
        messages: list[dict[str, Any]],
        tools: list | None = None,
        timeout: float = settings.LLM_CONFIG_TIMEOUT,
        router_model_group: str | None = None,
        prompt_name: str | None = None,
        **active_parameters: Any,
    ) -> ModelResponse | CustomStreamWrapper | AnthropicMessage | UITarsResponse:
        await _validate_custom_llm_api_base(self.original_llm_key, self.llm_config)
        openai_client = self.openai_client
        if self._custom_openrouter and isinstance(self.llm_config, LLMConfig):
            litellm_params = self.llm_config.litellm_params or {}
            openai_client = AsyncOpenAI(
                api_key=litellm_params.get("api_key") or settings.OPENROUTER_API_KEY,
                base_url=litellm_params.get("api_base") or settings.OPENROUTER_API_BASE,
                http_client=ForgeAsyncHttpxClientWrapper(follow_redirects=False),
                # An SDK retry re-spends the whole timeout against a stalled provider; leave
                # transient failures to the step-level retry instead.
                max_retries=0,
            )
        if openai_client:
            # Extract OpenRouter-specific and GitHub Copilot-specific parameters
            extra_headers = {}
            if settings.SKYVERN_APP_URL:
                extra_headers["HTTP-Referer"] = settings.SKYVERN_APP_URL
                extra_headers["X-Title"] = "Skyvern"

            # Add required headers for GitHub Copilot API
            if LLMAPIHandlerFactory.is_github_copilot_endpoint():
                extra_headers["Copilot-Integration-Id"] = "copilot-chat"

                # Add vision header when there are images in the request
                has_images = any(is_image_message(msg) for msg in messages)
                # Only set the header when there are actual images in the request
                if has_images:
                    extra_headers["Copilot-Vision-Request"] = "true"

            # Filter out parameters that OpenAI client doesn't support
            openai_params: dict[str, Any] = {}
            if "max_completion_tokens" in active_parameters:
                openai_params["max_completion_tokens"] = active_parameters["max_completion_tokens"]
            elif "max_tokens" in active_parameters:
                openai_params["max_tokens"] = active_parameters["max_tokens"]
            if "temperature" in active_parameters:
                openai_params["temperature"] = active_parameters["temperature"]
            if active_parameters.get("service_tier"):
                openai_params["service_tier"] = active_parameters["service_tier"]
            if active_parameters.get("reasoning_effort"):
                openai_params["reasoning_effort"] = active_parameters["reasoning_effort"]
            if tools:
                openai_params["tools"] = tools
            extra_body = active_parameters.get("extra_body")
            if isinstance(extra_body, dict):
                request_extra_body = dict(extra_body)
                for parameter_name in openai_params:
                    request_extra_body.pop(parameter_name, None)
                if request_extra_body:
                    openai_params["extra_body"] = request_extra_body

            # Custom OpenRouter models declare provider-specific passthrough (e.g. top_p,
            # extra_headers) via extra_parameters. The openai client only accepts known top-level
            # kwargs, so forward the rest through extra_body / extra_headers rather than dropping
            # them. SKY-13345.
            if self._custom_openrouter and isinstance(self.llm_config, LLMConfig):
                passthrough = custom_llm_passthrough_parameters(self.llm_config.litellm_params)
                for already_mapped in (
                    "max_completion_tokens",
                    "max_tokens",
                    "temperature",
                    "service_tier",
                    "reasoning_effort",
                    "extra_body",
                ):
                    passthrough.pop(already_mapped, None)
                passthrough_headers = passthrough.pop("extra_headers", None)
                if isinstance(passthrough_headers, dict):
                    extra_headers.update({str(key): str(value) for key, value in passthrough_headers.items()})
                if passthrough:
                    request_extra_body = dict(openai_params.get("extra_body") or {})
                    for key, value in passthrough.items():
                        request_extra_body.setdefault(key, value)
                    openai_params["extra_body"] = request_extra_body

            attempts = _openai_client_attempts(openai_client) if settings.ENFORCE_LLM_HARD_DEADLINE else None
            deadline = _llm_hard_deadline_seconds(timeout, attempts)
            try:
                provider_call = openai_client.chat.completions.create(
                    model=self.llm_key,
                    messages=messages,
                    extra_headers=extra_headers if extra_headers else None,
                    timeout=timeout,
                    **openai_params,
                )
                if deadline is None:
                    completion = await provider_call
                else:
                    try:
                        async with asyncio.timeout(deadline) as deadline_scope:
                            completion = await provider_call
                    except TimeoutError as e:
                        # A TimeoutError the scope did not raise came from inside the request;
                        # relabelling it as a deadline hit would bury its real cause.
                        if not deadline_scope.expired():
                            raise
                        LOG.warning(
                            "LLM request exceeded its hard deadline",
                            llm_key=self.llm_key,
                            model=self.llm_config.model_name,
                            timeout=timeout,
                            attempts=attempts,
                            deadline=deadline,
                        )
                        raise LLMProviderErrorRetryableTask(self.llm_key, cause=e) from e
                # Convert OpenAI ChatCompletion to litellm ModelResponse format
                # litellm.utils.convert_to_model_response_object expects a dict
                return litellm.ModelResponse(**completion.model_dump())
            finally:
                if self._custom_openrouter:
                    try:
                        await openai_client.close()
                    except Exception:
                        LOG.warning("Failed to close custom OpenRouter client", exc_info=True)

        if self._router is not None:
            # Router/fallback groups dispatch through the litellm.Router built in __init__. No
            # timeout kwarg: the router's own precedence lets per-deployment timeouts apply
            # (see _build_litellm_router). Direct configs fall through to acompletion below.
            return await self._router.acompletion(
                model=router_model_group or self._router_model_group,
                messages=messages,
                tools=tools,
                drop_params=True,
                **active_parameters,
            )

        if self._uses_anthropic_client:
            return await self._call_anthropic(messages, tools, timeout, prompt_name=prompt_name, **active_parameters)

        # Route UI-TARS models to custom handler instead of LiteLLM
        if self.llm_key and "UI_TARS" in self.llm_key:
            return await self._call_ui_tars(messages, tools, timeout, **active_parameters)

        if "ANTHROPIC_API_KEY" in self.llm_config.required_env_vars:
            # LiteLLM finds this key only in the process environment; settings also read it from a .env file.
            active_parameters.setdefault("api_key", settings.ANTHROPIC_API_KEY)
        async with _custom_llm_http_client(self.original_llm_key, self.llm_config, timeout) as custom_http_client:
            if custom_http_client is not None:
                active_parameters["client"] = custom_http_client
            return await litellm.acompletion(
                model=self.llm_config.model_name,
                messages=messages,
                tools=tools,
                timeout=timeout,
                drop_params=True,  # Drop unsupported parameters gracefully
                **active_parameters,
            )

    async def _call_anthropic(
        self,
        messages: list[dict[str, Any]],
        tools: list | None = None,
        timeout: float = settings.LLM_CONFIG_TIMEOUT,
        prompt_name: str | None = None,
        **active_parameters: dict[str, Any],
    ) -> AnthropicMessage:
        max_tokens = active_parameters.get("max_completion_tokens") or active_parameters.get("max_tokens") or 4096
        model_name = self.llm_config.model_name.replace("bedrock/", "").replace("anthropic/", "")
        betas = active_parameters.get("betas", NOT_GIVEN)
        thinking = active_parameters.get("thinking", NOT_GIVEN)
        output_config = active_parameters.get("output_config", NOT_GIVEN)
        extra_body: dict[str, Any] | None = None
        if output_config is not NOT_GIVEN:
            extra_body = {"output_config": output_config}
        LOG.info(
            "Anthropic request",
            model_name=model_name,
            betas=betas,
            tools=tools,
            timeout=timeout,
            messages_length=len(messages),
        )
        create_kwargs: dict[str, Any] = {
            "max_tokens": max_tokens,
            "messages": messages,
            "model": model_name,
            "tools": tools or NOT_GIVEN,
            "timeout": timeout,
            "betas": betas,
            "thinking": thinking,
        }
        if extra_body is not None:
            create_kwargs["extra_body"] = extra_body
        response = await app.ANTHROPIC_CLIENT.beta.messages.create(**create_kwargs)
        LOG.info(
            "Anthropic response",
            model_name=model_name,
            prompt_name=prompt_name,
            response_type=type(response).__name__,
            response_id=response.id,
            content_length=sum(len(block.text) for block in response.content if block.type == "text"),
            stop_reason=response.stop_reason,
            token_usage={"input_tokens": response.usage.input_tokens, "output_tokens": response.usage.output_tokens},
            betas=betas,
            tools=tools,
            timeout=timeout,
        )
        return response

    async def _call_ui_tars(
        self,
        messages: list[dict[str, Any]],
        tools: list | None = None,
        timeout: float = settings.LLM_CONFIG_TIMEOUT,
        **active_parameters: dict[str, Any],
    ) -> UITarsResponse:
        """Custom UI-TARS API call using OpenAI client with VolcEngine endpoint."""
        max_tokens = active_parameters.get("max_completion_tokens") or active_parameters.get("max_tokens") or 400
        model_name = self.llm_config.model_name.replace("volcengine/", "")

        if not app.UI_TARS_CLIENT:
            raise ValueError(
                "UI_TARS_CLIENT not initialized. Please ensure ENABLE_VOLCENGINE=true and VOLCENGINE_API_KEY is set."
            )

        LOG.info(
            "UI-TARS request",
            model_name=model_name,
            timeout=timeout,
            messages_length=len(messages),
        )

        # Use the UI-TARS client (which is OpenAI-compatible with VolcEngine)
        chat_completion: AsyncIterator[ChatCompletionChunk] = await app.UI_TARS_CLIENT.chat.completions.create(
            model=model_name,
            messages=messages,
            top_p=None,
            temperature=active_parameters.get("temperature", 0.0),
            max_tokens=max_tokens,
            stream=True,
            seed=None,
            stop=None,
            frequency_penalty=None,
            presence_penalty=None,
            timeout=timeout,
        )

        # Aggregate streaming response like in ByteDance example
        response_content = ""
        async for message in chat_completion:
            if message.choices[0].delta.content:
                response_content += message.choices[0].delta.content

        response = UITarsResponse(response_content, model_name)

        LOG.info(
            "UI-TARS response",
            model_name=model_name,
            response_length=len(response_content),
            timeout=timeout,
        )
        return response

    async def get_call_stats(
        self, response: ModelResponse | CustomStreamWrapper | AnthropicMessage | UITarsResponse
    ) -> LLMCallStats:
        empty_call_stats = LLMCallStats()

        # Handle OPENAI_COMPATIBLE provider GitHub Copilot
        if self.original_llm_key == "OPENAI_COMPATIBLE" and isinstance(response, (ModelResponse, CustomStreamWrapper)):
            input_tokens, output_tokens, reasoning_tokens, cached_tokens = LLMAPIHandlerFactory._extract_token_counts(
                response
            )
            return LLMCallStats(
                llm_cost=0,  # TODO: calculate the cost according to the price: https://github.com/features/copilot/plans
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cached_tokens=cached_tokens,
                reasoning_tokens=reasoning_tokens,
            )

        # Handle UI-TARS response (UITarsResponse object from _call_ui_tars)
        if isinstance(response, UITarsResponse):
            ui_tars_usage = response.usage
            return LLMCallStats(
                llm_cost=0,
                # TODO: calculate the cost according to the price: https://www.volcengine.com/docs/82379/1544106
                input_tokens=ui_tars_usage.get("prompt_tokens", 0),
                output_tokens=ui_tars_usage.get("completion_tokens", 0),
                cached_tokens=0,  # only part of model support cached tokens
                reasoning_tokens=0,
            )

        if isinstance(response, AnthropicMessage):
            usage = response.usage
            # Anthropic's totals leave out the tokens of a summary; its `compaction` entry holds them.
            billed = [usage, *(entry for entry in usage.iterations or [] if entry.type == "compaction")]
            input_tokens = sum(entry.input_tokens for entry in billed)
            output_tokens = sum(entry.output_tokens for entry in billed)
            cached_tokens = sum(entry.cache_read_input_tokens or 0 for entry in billed)
            cache_creation_tokens = sum(entry.cache_creation_input_tokens or 0 for entry in billed)
            # Anthropic's input_tokens leaves out cache reads and writes; LiteLLM's prompt_tokens, which every other
            # step records, includes both.
            prompt_tokens = input_tokens + cached_tokens + cache_creation_tokens
            requested_model = self.llm_config.model_name if isinstance(self.llm_config, LLMConfig) else None
            model, provider = LLMAPIHandlerFactory._get_cost_model_override(requested_model) or (
                response.model,
                "bedrock" if "anthropic." in response.model else "anthropic",
            )
            llm_cost = (
                3.0 * input_tokens + 15.0 * output_tokens + 0.3 * cached_tokens + 3.75 * cache_creation_tokens
            ) / 1000000
            llm_cost_available = True
            try:
                model_info = litellm.get_model_info(model=model, custom_llm_provider=provider)
                # get_model_info defaults absent prices to zero, including capability-only entries.
                pricing = litellm.model_cost.get(model_info.get("key"), {})
                if pricing.get("input_cost_per_token") is not None and pricing.get("output_cost_per_token") is not None:
                    input_cost, output_cost = litellm.cost_per_token(
                        model=model,
                        custom_llm_provider=provider,
                        prompt_tokens=prompt_tokens,
                        completion_tokens=output_tokens,
                        cache_read_input_tokens=cached_tokens,
                        cache_creation_input_tokens=cache_creation_tokens,
                    )
                    llm_cost = (input_cost + output_cost) * long_prompt_cost_multiplier(model, prompt_tokens)
            except Exception as exc:
                # LiteLLM 1.89.1 wraps its missing-model ValueError in a plain Exception.
                if isinstance(exc.__context__, ValueError) and str(exc.__context__).startswith(
                    "This model isn't mapped yet."
                ):
                    LOG.debug(
                        "Anthropic model has no LiteLLM pricing entry", model=model, provider=provider, error=str(exc)
                    )
                else:
                    LOG.warning("Failed to calculate Anthropic LLM cost", model=model, provider=provider, exc_info=True)
            return LLMCallStats(
                llm_cost=llm_cost,
                llm_cost_available=llm_cost_available,
                input_tokens=prompt_tokens,
                output_tokens=output_tokens,
                cached_tokens=cached_tokens,
                reasoning_tokens=usage.output_tokens_details.thinking_tokens if usage.output_tokens_details else 0,
            )
        elif isinstance(response, (ModelResponse, CustomStreamWrapper)):
            input_tokens, output_tokens, reasoning_tokens, cached_tokens = LLMAPIHandlerFactory._extract_token_counts(
                response
            )
            llm_cost = 0.0
            llm_cost_available = False
            if LLMAPIHandlerFactory._openrouter_model_name(self.original_llm_key, self.llm_config):
                reported_cost = LLMAPIHandlerFactory._extract_reported_usage_cost(response)
                if reported_cost is not None:
                    llm_cost = reported_cost
                    llm_cost_available = True
                else:
                    LOG.warning(
                        "OpenRouter response missing usage.cost; cost will be reported as 0",
                        llm_key=self.original_llm_key,
                        **_response_id_log_fields(response),
                    )
            else:
                computed_cost = LLMAPIHandlerFactory.billed_cost_or_none(response)
                if computed_cost is not None:
                    llm_cost = computed_cost
                    llm_cost_available = True
            return LLMCallStats(
                llm_cost=llm_cost,
                llm_cost_available=llm_cost_available,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cached_tokens=cached_tokens,
                reasoning_tokens=reasoning_tokens,
            )
        return empty_call_stats


class LLMCallerManager:
    _llm_callers: dict[str, LLMCaller] = {}

    @classmethod
    def get_llm_caller(cls, uid: str) -> LLMCaller | None:
        return cls._llm_callers.get(uid)

    @classmethod
    def set_llm_caller(cls, uid: str, llm_caller: LLMCaller) -> None:
        cls._llm_callers[uid] = llm_caller

    @classmethod
    def clear_llm_caller(cls, uid: str) -> None:
        if uid in cls._llm_callers:
            del cls._llm_callers[uid]

import json
from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_serializer, field_validator

from skyvern.config import settings
from skyvern.forge.sdk.api.llm.custom_llm_registry import is_custom_llm_model_name
from skyvern.forge.sdk.api.llm.us_only import require_us_only_route
from skyvern.forge.sdk.settings_manager import SettingsManager
from skyvern.forge.sdk.workflow.models.run_limits import MaxScreenshotScrolls
from skyvern.schemas.runs import GeoTarget, ProxyLocation, ProxyLocationInput, _validate_browser_address
from skyvern.utils.header_masking import mask_literal_header_values
from skyvern.utils.secret_headers import mask_header_values
from skyvern.utils.url_validators import WebhookUrl, validate_url

DEFAULT_WORKFLOW_TITLE = "New Workflow"
TASK_V2_TIMEOUT_WEBHOOK_DELIVERED_SENTINEL = "__timeout_webhook_delivered__"


class TaskV2Status(StrEnum):
    created = "created"
    queued = "queued"
    running = "running"
    failed = "failed"
    terminated = "terminated"
    canceled = "canceled"
    timed_out = "timed_out"
    completed = "completed"

    def is_final(self) -> bool:
        return self in [self.failed, self.terminated, self.canceled, self.timed_out, self.completed]


class TaskV2(BaseModel):
    model_config = ConfigDict(from_attributes=True, populate_by_name=True)

    observer_cruise_id: str = Field(alias="task_id")
    status: TaskV2Status
    organization_id: str
    workflow_run_id: str | None = None
    workflow_id: str | None = None
    workflow_permanent_id: str | None = None
    # Retain the association for authorization without exposing a new response field.
    browser_session_id: str | None = Field(default=None, exclude=True)
    prompt: str | None = None
    url: str | None = None
    summary: str | None = None
    output: dict[str, Any] | list | str | None = None
    totp_verification_url: str | None = None
    totp_identifier: str | None = None
    otp_request_id: str | None = None
    proxy_location: ProxyLocationInput = None
    webhook_callback_url: str | None = None
    webhook_failure_reason: str | None = None
    extracted_information_schema: dict | list | str | None = None
    error_code_mapping: dict | None = None
    workflow_system_prompt: str | None = None
    model: dict[str, Any] | None = None
    queued_at: datetime | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    max_screenshot_scrolls: int | None = Field(default=None, alias="max_screenshot_scrolling_times")
    extra_http_headers: dict[str, str] | None = None
    cdp_connect_headers: dict[str, str] | None = None
    browser_address: str | None = None
    run_with: str | None = None
    failure_category: list[dict[str, Any]] | None = None

    created_at: datetime
    modified_at: datetime

    @staticmethod
    def _parse_proxy_location(proxy_location: ProxyLocationInput | str) -> ProxyLocationInput:
        """Handle JSON strings that were persisted to the DB."""
        if proxy_location is None or isinstance(proxy_location, (ProxyLocation, GeoTarget, dict)):
            return proxy_location

        if isinstance(proxy_location, str):
            stripped = proxy_location.strip()
            if not stripped:
                return None

            if stripped.startswith("{"):
                try:
                    parsed = json.loads(stripped)
                    if isinstance(parsed, dict):
                        # Custom proxy URL dict: {"url": "http://..."}
                        if "url" in parsed and "country" not in parsed:
                            return parsed
                        # GeoTarget dict: {"country": "US", ...}
                        return GeoTarget.model_validate(parsed)
                except (json.JSONDecodeError, ValueError):
                    pass

            try:
                return ProxyLocation(stripped)
            except ValueError:
                return None

        return proxy_location

    @property
    def llm_key(self) -> str | None:
        """
        If the `TaskV2` has a `model` defined, then return the mapped llm_key for it.

        Otherwise return `None`.
        """

        if self.model:
            model_name = self.model.get("model_name")
            if model_name:
                mapping = SettingsManager.get_settings().get_model_name_to_llm_key(organization_id=self.organization_id)
                llm_key = mapping.get(model_name, {}).get("llm_key")
                if llm_key:
                    return llm_key
                require_us_only_route(model_name)
                if is_custom_llm_model_name(model_name):
                    raise ValueError("Custom LLM model not found for organization")

        return None

    @field_validator("url", "webhook_callback_url", "totp_verification_url")
    @classmethod
    def validate_urls(cls, url: str | None, info: ValidationInfo) -> str | None:
        if not url:
            return url

        return validate_url(url, field_name=info.field_name or "url")

    @field_validator("proxy_location", mode="before")
    @classmethod
    def deserialize_proxy_location(cls, proxy_location: ProxyLocationInput | str) -> ProxyLocationInput:
        return cls._parse_proxy_location(proxy_location)

    @field_serializer("cdp_connect_headers")
    def _mask_cdp_connect_headers(self, headers: dict[str, str] | None) -> dict[str, str] | None:
        return mask_header_values(headers)

    @field_serializer("extra_http_headers")
    def _mask_extra_http_headers(self, headers: dict[str, str] | None) -> dict[str, str] | None:
        return mask_literal_header_values(headers)

    @field_serializer("webhook_failure_reason")
    def _mask_internal_webhook_delivery_marker(self, failure_reason: str | None) -> str | None:
        if failure_reason == TASK_V2_TIMEOUT_WEBHOOK_DELIVERED_SENTINEL:
            return None
        return failure_reason


class ThoughtType(StrEnum):
    """
    Type of thought recorded during task execution.

    Note: Stored as VARCHAR in the database (not a PostgreSQL ENUM), so new values
    can be added without database migrations. See observer_thoughts.observer_thought_type column.
    """

    plan = "plan"
    metadata = "metadata"
    user_goal_check = "user_goal_check"
    internal_plan = "internal_plan"
    failure_describe = "failure_describe"
    termination = "termination"


class ThoughtScenario(StrEnum):
    """
    Scenario in which a thought was generated.

    Note: Stored as VARCHAR in the database (not a PostgreSQL ENUM), so new values
    can be added without database migrations. See observer_thoughts.observer_thought_scenario column.
    """

    generate_plan = "generate_plan"
    user_goal_check = "user_goal_check"
    failure_describe = "failure_describe"
    summarization = "summarization"
    generate_metadata = "generate_metadata"
    extract_loop_values = "extract_loop_values"
    generate_task_in_loop = "generate_task_in_loop"
    generate_task = "generate_general_task"
    termination = "termination"


class Thought(BaseModel):
    model_config = ConfigDict(from_attributes=True, populate_by_name=True)

    observer_thought_id: str = Field(alias="thought_id")
    observer_cruise_id: str = Field(alias="task_id")
    organization_id: str
    workflow_run_id: str | None = None
    workflow_run_block_id: str | None = None
    workflow_id: str | None = None
    workflow_permanent_id: str | None = None
    user_input: str | None = None
    observation: str | None = None
    thought: str | None = None
    answer: str | None = None
    observer_thought_type: ThoughtType | None = Field(alias="thought_type", default=ThoughtType.plan)
    observer_thought_scenario: ThoughtScenario | None = Field(alias="thought_scenario", default=None)
    output: dict[str, Any] | None = None
    input_token_count: int | None = None
    output_token_count: int | None = None
    reasoning_token_count: int | None = None
    cached_token_count: int | None = None
    thought_cost: float | None = None
    last_llm_model: str | None = None

    created_at: datetime
    modified_at: datetime


class TaskV2Metadata(BaseModel):
    url: str
    workflow_title: str = DEFAULT_WORKFLOW_TITLE

    @field_validator("url")
    @classmethod
    def validate_urls(cls, v: str | None) -> str | None:
        if not v:
            return v
        return validate_url(v)


class TaskV2Request(BaseModel):
    user_prompt: str
    url: str | None = None
    browser_session_id: str | None = None
    webhook_callback_url: WebhookUrl | None = None
    totp_verification_url: str | None = None
    totp_identifier: str | None = None
    otp_request_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=255,
        pattern=r"^otpr_[A-Za-z0-9_-]+$",
        description=(
            "Explicit request marker for strict run-bound OTP delivery. This field is accepted only "
            "on the otp-bound run endpoint; omit it to retain legacy behavior."
        ),
    )
    proxy_location: ProxyLocationInput = None
    publish_workflow: bool = False
    generate_script: bool | None = None
    extracted_information_schema: dict | list | str | None = None
    error_code_mapping: dict[str, str] | None = None
    workflow_system_prompt: str | None = None
    model: dict[str, Any] | None = None
    max_screenshot_scrolls: MaxScreenshotScrolls = Field(default=None)
    extra_http_headers: dict[str, str] | None = None
    cdp_connect_headers: dict[str, str] | None = None
    browser_address: str | None = None
    run_with: str | None = None
    ai_fallback: bool = False

    @field_validator("url", "totp_verification_url")
    @classmethod
    def validate_urls(cls, url: str | None, info: ValidationInfo) -> str | None:
        if not url:
            return url

        return validate_url(url, field_name=info.field_name or "url")

    @field_validator("browser_address")
    @classmethod
    def validate_browser_address(cls, browser_address: str | None) -> str | None:
        # Without the address check, this request has always accepted a malformed address.
        return _validate_browser_address(browser_address) if settings.ENABLE_URL_VALIDATION else browser_address

    @field_validator("proxy_location", mode="before")
    @classmethod
    def deserialize_proxy_location(cls, proxy_location: ProxyLocationInput | str) -> ProxyLocationInput:
        return TaskV2._parse_proxy_location(proxy_location)

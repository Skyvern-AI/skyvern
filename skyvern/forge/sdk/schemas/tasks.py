from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

from fastapi import status
from pydantic import BaseModel, Field, field_serializer, field_validator, model_validator
from typing_extensions import Self

from skyvern.errors.errors import drop_unsolicited_download_errors
from skyvern.exceptions import (
    InvalidTaskStatusTransition,
    SkyvernHTTPException,
    TaskAlreadyCanceled,
    TaskAlreadyTimeout,
)
from skyvern.forge.sdk.api.llm.custom_llm_registry import is_custom_llm_model_name
from skyvern.forge.sdk.api.llm.us_only import require_us_only_route
from skyvern.forge.sdk.db.enums import TaskType
from skyvern.forge.sdk.schemas.files import FileInfo
from skyvern.forge.sdk.settings_manager import SettingsManager
from skyvern.forge.sdk.workflow.models.run_limits import MaxScrapeScreenshots, MaxScreenshotScrolls
from skyvern.schemas.docs.doc_strings import PROXY_LOCATION_DOC_STRING
from skyvern.schemas.runs import ProxyLocationInput, _validate_browser_address
from skyvern.utils.header_masking import mask_literal_header_values
from skyvern.utils.prompt_truncation import EXTRACTION_GOAL_MAX_TOKENS
from skyvern.utils.secret_headers import mask_header_values
from skyvern.utils.token_counter import count_tokens
from skyvern.utils.url_validators import WebhookUrl, validate_url


class TaskBase(BaseModel):
    title: str | None = Field(
        default=None,
        description="The title of the task.",
        examples=["Get a quote for car insurance"],
    )
    url: str = Field(
        ...,
        description="Starting URL for the task.",
        examples=["https://www.geico.com"],
    )
    webhook_callback_url: str | None = Field(
        default=None,
        description="The URL to call when the task is completed.",
        examples=["https://my-webhook.com"],
    )
    webhook_failure_reason: str | None = Field(
        default=None,
        description="The reason for the webhook failure.",
    )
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
    navigation_goal: str | None = Field(
        default=None,
        description="The user's goal for the task.",
        examples=["Get a quote for car insurance"],
    )
    data_extraction_goal: str | None = Field(
        default=None,
        description="The user's goal for data extraction.",
        examples=["Extract the quote price"],
    )
    navigation_payload: dict[str, Any] | list | str | None = Field(
        default=None,
        description="The user's details needed to achieve the task.",
        examples=[{"name": "John Doe", "email": "john@doe.com"}],
    )
    error_code_mapping: dict[str, str] | None = Field(
        default=None,
        description="The mapping of error codes and their descriptions.",
        examples=[
            {
                "out_of_stock": "Return this error when the product is out of stock",
                "not_found": "Return this error when the product is not found",
            }
        ],
    )
    workflow_system_prompt: str | None = Field(
        default=None,
        description="System prompt applied to every LLM call for this task. Inherited from the workflow-level workflow_system_prompt when unset.",
        examples=["Never guess at an answer. If unsure, respond with UNKNOWN."],
    )
    proxy_location: ProxyLocationInput = Field(
        default=None,
        description=PROXY_LOCATION_DOC_STRING,
    )
    extracted_information_schema: dict[str, Any] | list | str | None = Field(
        default=None,
        description="The requested schema of the extracted information.",
    )
    extra_http_headers: dict[str, str] | None = Field(
        None, description="The extra HTTP headers for the requests in browser."
    )
    cdp_connect_headers: dict[str, str] | None = Field(
        None,
        description=(
            "HTTP headers attached ONLY to the CDP WebSocket handshake when connecting to "
            "a remote browser via browser_address. Use this for browser-provider auth. "
            "Never forwarded to target websites."
        ),
    )
    complete_criterion: str | None = Field(
        default=None, description="Criterion to complete", examples=["Complete if 'hello world' shows up on the page"]
    )
    terminate_criterion: str | None = Field(
        default=None,
        description="Criterion to terminate",
        examples=["Terminate if 'existing account' shows up on the page"],
    )
    task_type: TaskType | None = Field(
        default=TaskType.general,
        description="The type of the task",
        examples=[TaskType.general, TaskType.validation],
    )
    application: str | None = Field(
        default=None,
        description="The application for which the task is running",
        examples=["forms"],
    )
    include_action_history_in_verification: bool | None = Field(
        default=False,
        description="Whether to include the action history when verifying the task is complete",
        examples=[True, False],
    )
    max_scrape_screenshots: MaxScrapeScreenshots = None
    max_screenshot_scrolls: MaxScreenshotScrolls = Field(
        default=None,
        description="The maximum number of scrolls for the post action screenshot. When it's None or 0, it takes the current viewpoint screenshot.",
        examples=[10],
    )
    browser_address: str | None = Field(
        default=None,
        description="The CDP address for the task.",
        examples=["http://127.0.0.1:9222", "ws://127.0.0.1:9222/devtools/browser/1234567890"],
    )
    download_timeout: float | None = Field(
        default=None,
        description="The maximum time to wait for downloads to complete, in seconds. If not set, defaults to BROWSER_DOWNLOAD_TIMEOUT seconds.",
        examples=[15.0],
    )
    include_extracted_text: bool = Field(
        default=True,
        description="If False, omit the scraped page text dump from the extract-information prompt. ExtractionBlock opts out; everything else keeps the default.",
    )

    @field_serializer("cdp_connect_headers")
    def _mask_cdp_connect_headers(self, headers: dict[str, str] | None) -> dict[str, str] | None:
        return mask_header_values(headers)

    @field_serializer("extra_http_headers")
    def _mask_extra_http_headers(self, headers: dict[str, str] | None) -> dict[str, str] | None:
        return mask_literal_header_values(headers)


class TaskRequest(TaskBase):
    task_type: Literal[TaskType.general, TaskType.validation, TaskType.action] | None = Field(  # type: ignore[valid-type]
        default=TaskType.general,
        description="The type of the task",
        examples=[TaskType.general, TaskType.validation, TaskType.action],
    )

    url: str = Field(
        ...,
        description="Starting URL for the task.",
        examples=["https://www.geico.com"],
    )
    webhook_callback_url: WebhookUrl | None = Field(
        default=None,
        description="The URL to call when the task is completed.",
        examples=["https://my-webhook.com"],
    )
    totp_verification_url: str | None = None
    browser_session_id: str | None = None
    model: dict[str, Any] | None = None

    @model_validator(mode="after")
    def validate_url(self) -> Self:
        url = self.url
        browser_session_id = self.browser_session_id

        if len(url) == 0 and browser_session_id is not None:
            return self

        url_validation_result = validate_url(url)

        if url_validation_result is None:
            raise SkyvernHTTPException(message="Invalid url: missing host.", status_code=status.HTTP_400_BAD_REQUEST)

        self.url = url_validation_result
        return self

    @field_validator("data_extraction_goal")
    @classmethod
    def validate_data_extraction_goal_size(cls, goal: str | None) -> str | None:
        if goal is None:
            return goal
        token_count = count_tokens(goal)
        if token_count > EXTRACTION_GOAL_MAX_TOKENS:
            raise SkyvernHTTPException(
                message=f"data_extraction_goal is too large ({token_count:,} tokens). Maximum is {EXTRACTION_GOAL_MAX_TOKENS:,} tokens.",
                status_code=status.HTTP_400_BAD_REQUEST,
            )
        return goal

    @field_validator("browser_address")
    @classmethod
    def validate_browser_address(cls, browser_address: str | None) -> str | None:
        return _validate_browser_address(browser_address)

    @field_validator("totp_verification_url")
    @classmethod
    def validate_totp_verification_url(cls, url: str | None) -> str | None:
        if not url:
            return url

        return validate_url(url, field_name="totp_verification_url")


class PromptedTaskRequest(TaskRequest):
    ai_fallback: bool | None = Field(
        default=False,
        description="Whether to use AI fallback when the task fails.",
        examples=[True, False],
    )
    publish_workflow: bool | None = Field(
        default=False,
        description="Whether to publish the workflow created from the prompt.",
        examples=[True, False],
    )
    generate_script: bool | None = Field(
        default=None,
        description="Whether to generate scripts for runs of the workflow created from the prompt.",
        examples=[True, False],
    )
    run_with: str | None = Field(
        default=None,
        description="The executor to run the task with.",
        examples=["code", "agent"],
    )
    user_prompt: str = Field(
        ...,
        description="The user's prompt for the task.",
        examples=["Get a quote for car insurance"],
    )


class TaskStatus(StrEnum):
    created = "created"
    queued = "queued"
    running = "running"
    timed_out = "timed_out"
    failed = "failed"
    terminated = "terminated"
    completed = "completed"
    canceled = "canceled"

    def is_final(self) -> bool:
        return self in {
            TaskStatus.failed,
            TaskStatus.terminated,
            TaskStatus.completed,
            TaskStatus.timed_out,
            TaskStatus.canceled,
        }

    def can_update_to(self, new_status: TaskStatus) -> bool:
        allowed_transitions: dict[TaskStatus, set[TaskStatus]] = {
            TaskStatus.created: {
                TaskStatus.queued,
                TaskStatus.running,
                TaskStatus.timed_out,
                TaskStatus.failed,
                TaskStatus.canceled,
            },
            TaskStatus.queued: {
                TaskStatus.running,
                TaskStatus.timed_out,
                TaskStatus.failed,
                TaskStatus.canceled,
            },
            TaskStatus.running: {
                TaskStatus.completed,
                TaskStatus.failed,
                TaskStatus.terminated,
                TaskStatus.timed_out,
                TaskStatus.canceled,
            },
            TaskStatus.failed: set(),
            TaskStatus.terminated: set(),
            TaskStatus.completed: set(),
            TaskStatus.timed_out: set(),
            TaskStatus.canceled: {TaskStatus.completed},
        }
        return new_status in allowed_transitions[self]

    def requires_extracted_info(self) -> bool:
        status_requires_extracted_information = {TaskStatus.completed}
        return self in status_requires_extracted_information

    def cant_have_extracted_info(self) -> bool:
        # failed/terminated may carry a PARTIAL extraction — a budget-capped run's staged output
        # survives the failure rather than being discarded with it. Pre-run statuses cannot.
        status_cant_have_extracted_information = {
            TaskStatus.created,
            TaskStatus.queued,
            TaskStatus.running,
        }
        return self in status_cant_have_extracted_information

    def requires_failure_reason(self) -> bool:
        status_requires_failure_reason = {TaskStatus.failed, TaskStatus.terminated}
        return self in status_requires_failure_reason


class Task(TaskBase):
    created_at: datetime = Field(
        ...,
        description="The creation datetime of the task.",
        examples=["2023-01-01T00:00:00Z"],
    )
    modified_at: datetime = Field(
        ...,
        description="The modification datetime of the task.",
        examples=["2023-01-01T00:00:00Z"],
    )
    task_id: str = Field(
        ...,
        description="The ID of the task.",
        examples=["50da533e-3904-4401-8a07-c49adf88b5eb"],
    )
    status: TaskStatus = Field(..., description="The status of the task.", examples=["created"])
    extracted_information: dict[str, Any] | list | str | None = Field(
        None,
        description="The extracted information from the task.",
    )
    failure_reason: str | None = Field(
        None,
        description="The reason for the task failure.",
    )
    organization_id: str
    workflow_run_id: str | None = None
    attempt_number: int | None = None
    workflow_permanent_id: str | None = None
    browser_session_id: str | None = None
    requested_by: str | None = Field(default=None, exclude=True)
    order: int | None = None
    retry: int | None = None
    max_steps_per_run: int | None = None
    errors: list[dict[str, Any]] = []
    failure_category: list[dict[str, Any]] | None = None
    model: dict[str, Any] | None = None
    queued_at: datetime | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None

    @property
    def llm_key(self) -> str | None:
        """Resolve the task's explicit model mapping, if any."""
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

    def validate_update(
        self,
        status: TaskStatus,
        extracted_information: dict[str, Any] | list | str | None,
        failure_reason: str | None = None,
    ) -> None:
        old_status = self.status

        if not old_status.can_update_to(status):
            if old_status == TaskStatus.canceled:
                raise TaskAlreadyCanceled(new_status=status, task_id=self.task_id)
            if old_status == TaskStatus.timed_out:
                raise TaskAlreadyTimeout(task_id=self.task_id)
            raise InvalidTaskStatusTransition(old_status=old_status, new_status=status, task_id=self.task_id)

        if status.requires_failure_reason() and failure_reason is None:
            raise ValueError(f"status_requires_failure_reason({status},{self.task_id}")

        if status.requires_extracted_info() and self.data_extraction_goal and extracted_information is None:
            raise ValueError(f"status_requires_extracted_information({status},{self.task_id})")

        if status.cant_have_extracted_info() and extracted_information is not None:
            raise ValueError(f"status_cant_have_extracted_information({self.task_id})")

        if self.failure_reason is not None and failure_reason is not None:
            raise ValueError(f"cant_override_failure_reason({self.task_id})")

    def to_task_response(
        self,
        action_screenshot_urls: list[str] | None = None,
        screenshot_url: str | None = None,
        recording_url: str | None = None,
        recording_archived: bool = False,
        browser_console_log_url: str | None = None,
        downloaded_files: list[FileInfo] | None = None,
        failure_reason: str | None = None,
        step_count: int | None = None,
    ) -> TaskResponse:
        return TaskResponse(
            request=self,
            task_id=self.task_id,
            status=self.status,
            created_at=self.created_at,
            modified_at=self.modified_at,
            queued_at=self.queued_at,
            started_at=self.started_at,
            finished_at=self.finished_at,
            extracted_information=self.extracted_information,
            failure_reason=failure_reason or self.failure_reason,
            failure_category=self.failure_category,
            webhook_failure_reason=self.webhook_failure_reason,
            action_screenshot_urls=action_screenshot_urls,
            screenshot_url=screenshot_url,
            recording_url=recording_url,
            recording_archived=recording_archived,
            browser_console_log_url=browser_console_log_url,
            downloaded_files=downloaded_files,
            downloaded_file_urls=[file.url for file in downloaded_files] if downloaded_files else None,
            errors=drop_unsolicited_download_errors(self.errors, downloaded_files=downloaded_files),
            max_steps_per_run=self.max_steps_per_run,
            workflow_run_id=self.workflow_run_id,
            max_screenshot_scrolls=self.max_screenshot_scrolls,
            max_scrape_screenshots=self.max_scrape_screenshots,
            step_count=step_count,
            browser_session_id=self.browser_session_id,
        )


class TaskResponse(BaseModel):
    request: TaskBase
    task_id: str
    status: TaskStatus
    created_at: datetime
    modified_at: datetime
    extracted_information: list | dict[str, Any] | str | None = None
    action_screenshot_urls: list[str] | None = None
    screenshot_url: str | None = None
    recording_url: str | None = None
    recording_archived: bool = False
    browser_console_log_url: str | None = None
    downloaded_files: list[FileInfo] | None = None
    downloaded_file_urls: list[str] | None = None
    failure_reason: str | None = None
    failure_category: list[dict[str, Any]] | None = None
    webhook_failure_reason: str | None = None
    errors: list[dict[str, Any]] = []
    max_steps_per_run: int | None = None
    workflow_run_id: str | None = None
    queued_at: datetime | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    max_scrape_screenshots: MaxScrapeScreenshots = None
    max_screenshot_scrolls: int | None = None
    step_count: int | None = None
    browser_session_id: str | None = None


class TaskOutput(BaseModel):
    task_id: str
    status: TaskStatus
    extracted_information: list | dict[str, Any] | str | None = None
    failure_reason: str | None = None
    errors: list[dict[str, Any]] = []
    failure_category: list[dict[str, Any]] | None = None
    downloaded_files: list[FileInfo] | None = None
    downloaded_file_urls: list[str] | None = None  # For backward compatibility
    # Persisted artifact ids for refresh-on-read (mirrors task_screenshot_artifact_ids).
    # When set, the workflow-run-status response rebuilds ``downloaded_files`` and
    # ``downloaded_file_urls`` from these IDs every API fetch so a presigned URL
    # captured at execution time never makes it to the client.
    downloaded_file_artifact_ids: list[str] | None = None
    task_screenshots: list[str] | None = None
    workflow_screenshots: list[str] | None = None
    task_screenshot_artifact_ids: list[str] | None = None
    workflow_screenshot_artifact_ids: list[str] | None = None

    @staticmethod
    def from_task(
        task: Task,
        downloaded_files: list[FileInfo] | None = None,
        task_screenshot_artifact_ids: list[str] | None = None,
        workflow_screenshot_artifact_ids: list[str] | None = None,
    ) -> TaskOutput:
        # For backward compatibility, extract just the URLs from FileInfo objects
        downloaded_file_urls = [file_info.url for file_info in downloaded_files] if downloaded_files else None
        # Carry artifact ids through so the API can rebuild fresh signed URLs.
        downloaded_file_artifact_ids = (
            [fi.artifact_id for fi in downloaded_files if fi.artifact_id] if downloaded_files else None
        ) or None

        return TaskOutput(
            task_id=task.task_id,
            status=task.status,
            extracted_information=task.extracted_information,
            failure_reason=task.failure_reason,
            errors=drop_unsolicited_download_errors(task.errors, downloaded_files=downloaded_files),
            failure_category=task.failure_category,
            downloaded_files=downloaded_files,
            downloaded_file_urls=downloaded_file_urls,
            downloaded_file_artifact_ids=downloaded_file_artifact_ids,
            task_screenshot_artifact_ids=task_screenshot_artifact_ids,
            workflow_screenshot_artifact_ids=workflow_screenshot_artifact_ids,
        )


class CreateTaskResponse(BaseModel):
    task_id: str


class OrderBy(StrEnum):
    created_at = "created_at"
    modified_at = "modified_at"


class SortDirection(StrEnum):
    asc = "asc"
    desc = "desc"


class ModelsResponse(BaseModel):
    models: dict[str, str]

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field, field_serializer


class ArtifactType(StrEnum):
    RECORDING = "recording"
    AUDIO = "audio"
    SESSION_REPLAY = "session_replay"
    EVAL_SCORE = "eval_score"
    EVAL_TRAJECTORY = "eval_trajectory"
    EVAL_RUBRICS = "eval_rubrics"
    BROWSER_CONSOLE_LOG = "browser_console_log"
    BROWSER_SESSION_ACTION_LOG = "browser_session_action_log"

    SKYVERN_LOG = "skyvern_log"
    SKYVERN_LOG_RAW = "skyvern_log_raw"

    # DEPRECATED. pls use SCREENSHOT_LLM, SCREENSHOT_ACTION or SCREENSHOT_FINAL
    SCREENSHOT = "screenshot"

    # USE THESE for screenshots
    SCREENSHOT_LLM = "screenshot_llm"
    SCREENSHOT_ACTION = "screenshot_action"
    SCREENSHOT_FINAL = "screenshot_final"
    SCREENSHOT_PROXY = "screenshot_proxy"
    SCREENSHOT_PRE_SUBMIT = "screenshot_pre_submit"

    LLM_PROMPT = "llm_prompt"
    LLM_REQUEST = "llm_request"
    LLM_RESPONSE = "llm_response"
    LLM_RESPONSE_PARSED = "llm_response_parsed"
    LLM_RESPONSE_RENDERED = "llm_response_rendered"
    VISIBLE_ELEMENTS_ID_CSS_MAP = "visible_elements_id_css_map"
    VISIBLE_ELEMENTS_ID_FRAME_MAP = "visible_elements_id_frame_map"
    VISIBLE_ELEMENTS_TREE = "visible_elements_tree"
    VISIBLE_ELEMENTS_TREE_TRIMMED = "visible_elements_tree_trimmed"
    VISIBLE_ELEMENTS_TREE_IN_PROMPT = "visible_elements_tree_in_prompt"

    HASHED_HREF_MAP = "hashed_href_map"

    # DEPRECATED. pls use VISIBLE_ELEMENTS_ID_CSS_MAP
    VISIBLE_ELEMENTS_ID_XPATH_MAP = "visible_elements_id_xpath_map"

    # DEPRECATED. pls use HTML_SCRAPE or HTML_ACTION
    HTML = "html"

    # USE THESE for htmls
    HTML_SCRAPE = "html_scrape"
    HTML_ACTION = "html_action"
    # Task V3: the page as it stood immediately before a submit-shaped action, form state reflected.
    HTML_PRE_SUBMIT = "html_pre_submit"

    # Debugging
    TRACE = "trace"
    HAR = "har"

    # Script files
    SCRIPT_FILE = "script_file"

    # PDF files
    PDF = "pdf"

    # Step archive: one ZIP per step containing all step artifacts (text + screenshots)
    STEP_ARCHIVE = "step_archive"

    # Task archive: one ZIP per task containing task-level cleanup artifacts (HAR, trace)
    TASK_ARCHIVE = "task_archive"

    SEARCH_RESPONSE = "search_response"
    BLOCK_INPUTS = "block_inputs"

    # Files downloaded by the browser during a run (stored in the uploads bucket, not the artifacts bucket).
    DOWNLOAD = "download"

    # Read-side sentinel for a row written by a newer image; never written.
    UNKNOWN = "unknown"


# What a run delivers. Every other type is a record of the run, which an organization can choose not to store.
ALWAYS_STORED_ARTIFACT_TYPES = frozenset({ArtifactType.SCRIPT_FILE, ArtifactType.PDF, ArtifactType.DOWNLOAD})


class Artifact(BaseModel):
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

    @field_serializer("created_at", "modified_at", when_used="json")
    def serialize_datetime_to_isoformat(self, value: datetime) -> str:
        return value.isoformat()

    artifact_id: str
    artifact_type: ArtifactType
    uri: str
    bundle_key: str | None = None
    checksum: str | None = None
    configured_name_sha256: str | None = Field(default=None, exclude=True)
    download_filename: str | None = Field(default=None, exclude=True)
    file_size: int | None = None
    task_id: str | None = None
    step_id: str | None = None
    workflow_run_id: str | None = None
    workflow_run_block_id: str | None = None
    run_id: str | None = None
    browser_session_id: str | None = None
    observer_cruise_id: str | None = None
    observer_thought_id: str | None = None
    ai_suggestion_id: str | None = None
    signed_url: str | None = None
    archived: bool = False
    organization_id: str
    action_id: str | None = Field(
        default=None,
        description="The action this screenshot was taken for. Set only on screenshot_action artifacts that belong to an action, and only in the response of GET /v1/runs/{run_id}/artifacts. When one screenshot covers several actions, this is the first of them.",
    )
    action_type: str | None = Field(
        default=None,
        description="The type of the action this screenshot was taken for, such as click or input_text.",
    )
    action_order: int | None = Field(
        default=None,
        description="The order of that action, starting at 0: within its step on the step engine, within its task on Task V3. Sort by created_at for capture order.",
    )

    def __getitem__(self, key: str) -> Any:
        return getattr(self, key)


class ArtifactSignedUrl(BaseModel):
    artifact_id: str
    signed_url: str
    expires_at: int | None = None
    """Unix seconds when signed_url stops working; None when the backing store controls expiry."""


class LogEntityType(StrEnum):
    STEP = "step"
    TASK = "task"
    WORKFLOW_RUN = "workflow_run"
    WORKFLOW_RUN_BLOCK = "workflow_run_block"
    TASK_V2 = "task_v2"
    EMBER_CHAT = "workflow_copilot_chat"

import hashlib
import json
from datetime import datetime
from typing import Any, List

from pydantic import (
    BaseModel,
    Field,
    PrivateAttr,
    SerializerFunctionWrapHandler,
    ValidationInfo,
    computed_field,
    field_serializer,
    field_validator,
    model_serializer,
    model_validator,
)
from pydantic.json_schema import SkipJsonSchema
from typing_extensions import Self, deprecated

from skyvern.forge.failure_classifier import customer_failure_category
from skyvern.forge.sdk.db.enums import (
    BrowserSeedSource,
    WorkflowBuildSource,
    WorkflowRunStatus,
    WorkflowRunTriggerType,
)
from skyvern.forge.sdk.schemas.files import FileInfo
from skyvern.forge.sdk.schemas.task_v2 import TaskV2
from skyvern.forge.sdk.workflow.exceptions import (
    InvalidFinallyBlockLabel,
    NonTerminalFinallyBlock,
    WorkflowDefinitionHasDuplicateBlockLabels,
)
from skyvern.forge.sdk.workflow.models.block import BlockTypeVar, ForLoopBlock, WhileLoopBlock, get_all_blocks
from skyvern.forge.sdk.workflow.models.parameter import PARAMETER_TYPE, OutputParameter
from skyvern.forge.sdk.workflow.models.run_limits import (
    WORKFLOW_RUN_MAX_ELAPSED_TIME_MINUTES,
    MaxScreenshotScrolls,
    reject_bool_max_elapsed_time_minutes,
)
from skyvern.forge.sdk.workflow.models.validators import (
    normalize_blank_totp_identifier,
    normalize_run_metadata,
    normalize_run_with,
)
from skyvern.schemas.browser_settings import BrowserSettings, BrowserSettingsReceipt
from skyvern.schemas.run_enums import RunEngine
from skyvern.schemas.runs import (
    BROWSER_ADDRESS_SERVER_ASSIGNED_CONTEXT_KEY,
    BROWSER_TYPE_ATTACH_CONFLICT_MESSAGE,
    ProxyLocationInput,
    ScriptRunResponse,
    WorkflowRunAttempt,
    _browser_address_is_server_assigned,
    _browser_session_is_server_assigned,
    _validate_browser_address,
    browser_type_attach_conflict,
    normalize_browser_type,
)
from skyvern.schemas.workflows import WorkflowRetryPolicy, WorkflowStatus
from skyvern.utils.header_masking import mask_literal_header_values
from skyvern.utils.secret_headers import mask_header_values
from skyvern.utils.url_validators import validate_url


@deprecated("Use WorkflowRunRequest instead")
class WorkflowRequestBody(BaseModel):
    data: dict[str, Any] | None = None
    proxy_location: ProxyLocationInput = None
    webhook_callback_url: str | None = None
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
    browser_session_id: str | None = None
    browser_profile_id: str | None = None
    start_fresh_browser: bool = False
    reuse_browser_session: bool | None = None
    max_screenshot_scrolls: MaxScreenshotScrolls = Field(default=None)
    max_elapsed_time_minutes: int | None = Field(default=None, ge=1, le=WORKFLOW_RUN_MAX_ELAPSED_TIME_MINUTES)
    extra_http_headers: dict[str, str] | None = None
    cdp_connect_headers: dict[str, str] | None = None
    browser_address: str | None = None
    run_with: str | None = None
    browser_type: str | None = None
    ai_fallback: bool | None = None
    run_metadata: dict[str, str] | None = None

    _normalize_totp_identifier = field_validator("totp_identifier")(normalize_blank_totp_identifier)

    @field_validator("max_elapsed_time_minutes", mode="before")
    @classmethod
    def validate_max_elapsed_time_minutes(cls, value: object) -> object:
        return reject_bool_max_elapsed_time_minutes(value)

    @field_validator("webhook_callback_url", "totp_verification_url")
    @classmethod
    def validate_urls(cls, url: str | None, info: ValidationInfo) -> str | None:
        if not url:
            return url
        return validate_url(url, field_name=info.field_name or "url")

    @field_validator("run_metadata")
    @classmethod
    def validate_run_metadata(cls, v: dict[str, str] | None) -> dict[str, str] | None:
        return normalize_run_metadata(v)

    @field_validator("browser_type", mode="before")
    @classmethod
    def _normalize_browser_type(cls, v: str | None) -> str | None:
        return normalize_browser_type(v)

    @field_validator("browser_address")
    @classmethod
    def validate_browser_address(cls, browser_address: str | None, info: ValidationInfo) -> str | None:
        if info.context and info.context.get(BROWSER_ADDRESS_SERVER_ASSIGNED_CONTEXT_KEY):
            return browser_address
        return _validate_browser_address(browser_address)

    @model_validator(mode="after")
    def _reject_browser_type_with_attached_browser(self, info: ValidationInfo) -> Self:
        if not browser_type_attach_conflict(
            browser_type=self.browser_type,
            browser_session_id=self.browser_session_id,
            browser_address=self.browser_address,
        ):
            return self
        # A raw browser_type+attachment conflict exists. Reconstruction re-materializes the server's own
        # persisted state (a typed run can legitimately gain a server-generated session), so a
        # SERVER-ASSIGNED session/address is excused; a caller-supplied one (no context) still 422s.
        session_ok = self.browser_session_id is None or _browser_session_is_server_assigned(info)
        address_ok = self.browser_address is None or _browser_address_is_server_assigned(info)
        if session_ok and address_ok:
            return self
        raise ValueError(BROWSER_TYPE_ATTACH_CONFLICT_MESSAGE)

    @model_validator(mode="after")
    def _reject_start_fresh_with_session(self) -> Self:
        # Covers the legacy /workflows/{id}/run endpoint, which parses this body directly. Upstream
        # request models reject the combo too, so no internal construction ever sets both.
        if self.start_fresh_browser and self.browser_session_id:
            raise ValueError(
                "start_fresh_browser cannot be combined with browser_session_id — "
                "a live session is the browser for the run."
            )
        return self

    @model_validator(mode="after")
    def _reject_start_fresh_with_profile(self) -> Self:
        if self.start_fresh_browser and self.browser_profile_id:
            raise ValueError(
                "start_fresh_browser cannot be combined with browser_profile_id — "
                "pick one: a fresh browser or a specific profile."
            )
        return self

    @model_validator(mode="after")
    def _reject_start_fresh_with_address(self) -> Self:
        if self.start_fresh_browser and self.browser_address:
            raise ValueError(
                "start_fresh_browser cannot be combined with browser_address — "
                "connecting to an existing remote browser reuses its session state."
            )
        return self


@deprecated("Use WorkflowRunResponse instead")
class RunWorkflowResponse(BaseModel):
    workflow_id: str
    workflow_run_id: str

    @computed_field(description="Alias of `workflow_id` (the agent's `wpid_` permanent ID).")  # type: ignore[prop-decorator]
    @property
    def agent_id(self) -> str:
        return self.workflow_id

    @computed_field(description="Alias of `workflow_run_id`.")  # type: ignore[prop-decorator]
    @property
    def agent_run_id(self) -> str:
        return self.workflow_run_id


class WorkflowDefinition(BaseModel):
    version: int = 1
    parameters: list[PARAMETER_TYPE]
    blocks: List[BlockTypeVar]
    finally_block_label: str | None = None
    error_code_mapping: dict[str, str] | None = None
    retry_policy: WorkflowRetryPolicy | None = Field(
        default=None,
        description="Optional policy for retrying eligible terminal workflow runs",
    )
    workflow_system_prompt: str | None = None
    completion_contract: dict[str, Any] | None = Field(
        default=None,
        description="Ember-managed: what a run of this workflow must produce, graded at run finalization. Derived from the request when a workflow is accepted; not intended to be authored by hand.",
    )
    browser_settings: BrowserSettings | None = Field(
        default=None,
        description="Settings applied to every browser this workflow version creates.",
    )

    # An omitted key tells a save to keep the previous version's settings, while an explicit null clears them.
    # No return annotation: pydantic would publish it as the response schema in place of the model's fields.
    @model_serializer(mode="wrap")
    def _omit_unset_browser_settings(self, handler: SerializerFunctionWrapHandler):  # type: ignore[no-untyped-def]
        data = handler(self)
        if "browser_settings" not in self.model_fields_set and isinstance(data, dict):
            data.pop("browser_settings", None)
        return data

    def validate(self) -> None:
        all_labels: set[str] = set()
        duplicate_labels: set[str] = set()

        def _collect_labels(blocks: list[BlockTypeVar]) -> None:
            for block in blocks:
                if block.label in all_labels:
                    duplicate_labels.add(block.label)
                else:
                    all_labels.add(block.label)
                if isinstance(block, (ForLoopBlock, WhileLoopBlock)) and block.loop_blocks:
                    _collect_labels(block.loop_blocks)

        _collect_labels(self.blocks)

        if duplicate_labels:
            raise WorkflowDefinitionHasDuplicateBlockLabels(duplicate_labels)

        if self.finally_block_label:
            # finally_block_label must reference a top-level block
            top_level_labels = {block.label for block in self.blocks}
            if self.finally_block_label not in top_level_labels:
                raise InvalidFinallyBlockLabel(self.finally_block_label, list(top_level_labels))
            for block in self.blocks:
                if block.label == self.finally_block_label and block.next_block_label is not None:
                    raise NonTerminalFinallyBlock(self.finally_block_label)


EMBER_TEST_WORKFLOW_CREATOR = "copilot_test"
WORKFLOW_HUMAN_SAVE = "interactive_human:"


def viewer_saved_workflow(requested_by: str | None, edited_for: str | None, edited_by: str | None, viewer: str) -> bool:
    return requested_by == f"{WORKFLOW_HUMAN_SAVE}{viewer}" and (edited_for or edited_by) == viewer


class CodeBlockWarning(BaseModel):
    """A non-blocking notice about one block or field, returned by a draft check or a save."""

    block_label: str | None = None
    path: str
    code: str
    message: str


class Workflow(BaseModel):
    _authority_epoch: int | None = PrivateAttr(default=None)
    _authority_workflow_id: str | None = PrivateAttr(default=None)
    _authority_workflow_organization_id: str | None = PrivateAttr(default=None)
    workflow_id: str
    organization_id: str
    title: str
    workflow_permanent_id: str
    version: int

    @computed_field(  # type: ignore[prop-decorator]
        description="Alias of `workflow_permanent_id` — the stable agent identifier (starts with `wpid_`)."
    )
    @property
    def agent_id(self) -> str:
        return self.workflow_permanent_id

    is_saved_task: bool
    is_template: bool = False
    description: str | None = None
    workflow_definition: WorkflowDefinition
    proxy_location: ProxyLocationInput = None
    webhook_callback_url: str | None = None
    totp_verification_url: str | None = None
    totp_identifier: str | None = None
    persist_browser_session: bool = False
    reuse_browser_session: bool = False
    mask_secrets: bool = False
    pin_saved_session_ip: bool = False
    browser_profile_id: str | None = None
    browser_profile_key: str | None = None
    model: dict[str, Any] | None = None
    status: WorkflowStatus = WorkflowStatus.published
    max_screenshot_scrolls: int | None = None
    max_elapsed_time_minutes: int | None = None
    extra_http_headers: dict[str, str] | None = None
    cdp_connect_headers: dict[str, str] | None = None
    run_with: str = "agent"
    browser_type: str | None = None
    ai_fallback: bool = True
    cache_key: str | None = None
    adaptive_caching: bool = False
    enable_self_healing: bool = False
    code_version: int | None = None
    generate_script_on_terminal: bool = False
    run_sequentially: bool | None = None
    sequential_key: str | None = None
    folder_id: str | None = None
    import_error: str | None = None
    created_by: str | None = Field(
        default=None,
        description=(
            "Who created this version: a user ID, or `copilot` when Ember did. "
            "`copilot` means Ember; `copilot_test` marks a draft Ember saved to test a build."
        ),
    )
    edited_by: str | None = Field(
        default=None, description="Who last edited this version: a user ID, or `copilot`. `copilot` means Ember."
    )
    # Kept out of the API: a Copilot rollback writes it back, so a restored version answers to its original person.
    edited_for: str | None = Field(default=None, exclude=True)
    # Kept out of the API: None means the save provenance is unknown.
    requested_by: str | None = Field(default=None, exclude=True)
    viewer_has_saved: SkipJsonSchema[bool | None] = None
    saved_by_another_person: SkipJsonSchema[bool | None] = None
    # Response-only: set on the response to a save, None everywhere else. Entries are dumped CodeBlockWarning
    # models, because a model type here is published as a schema component even though the field is hidden.
    code_block_warnings: SkipJsonSchema[list[dict[str, str | None]] | None] = None
    build_source: WorkflowBuildSource | None = Field(
        default=None,
        description=(
            "Which surface wrote this version: ui, copilot (Ember), mcp, cli, api, or internal. "
            "Null before tracking began."
        ),
    )
    # Lineage-derived (any version copilot-stamped); user saves re-stamp created_by/edited_by,
    # so the current version alone is not durable.
    copilot_authored: bool = Field(
        default=False,
        description="Deprecated: same value as `ember_authored`.",
        json_schema_extra={"deprecated": True},
    )

    @computed_field(  # type: ignore[prop-decorator]
        description="True when Ember wrote any version of this agent. Populated by the detail endpoint only."
    )
    @property
    def ember_authored(self) -> bool:
        return self.copilot_authored

    effective_default_engine: RunEngine | None = Field(
        default=None,
        description="The engine a task block with no `engine` set runs on in this agent, or null when "
        "engine routing decides it. Populated by the detail endpoint only.",
    )
    # Set by the detail GET; elsewhere the key is omitted, since a null would claim routing decides the engine.
    _effective_default_engine_computed: bool = PrivateAttr(default=False)
    original_created_by: str | None = Field(
        default=None,
        description=(
            "Who created the agent's first version. `copilot` means Ember. "
            "Populated by the list and detail endpoints only."
        ),
    )
    # Elsewhere the key is omitted: a null claims no user created the agent, which denies an own-agent delete.
    _original_created_by_computed: bool = PrivateAttr(default=False)
    original_created_at: datetime | None = Field(
        default=None,
        description="When the agent's first version was created. Populated by the list endpoint only.",
    )

    @field_validator("run_with", mode="before")
    @classmethod
    def _normalize_run_with(cls, v: str | None) -> str:
        return normalize_run_with(v)

    @field_serializer("cdp_connect_headers")
    def _mask_cdp_connect_headers(self, headers: dict[str, str] | None) -> dict[str, str] | None:
        return mask_header_values(headers)

    @field_serializer("extra_http_headers")
    def _mask_extra_http_headers(self, headers: dict[str, str] | None) -> dict[str, str] | None:
        return mask_literal_header_values(headers)

    # No return annotation: pydantic would publish it as the response schema in place of the model's fields.
    @model_serializer(mode="wrap")
    def _omit_uncomputed_fields(self, handler: SerializerFunctionWrapHandler):  # type: ignore[no-untyped-def]
        data = handler(self)
        if not self._effective_default_engine_computed:
            data.pop("effective_default_engine", None)
        if not self._original_created_by_computed:
            data.pop("original_created_by", None)
        if self.viewer_has_saved is None:
            data.pop("viewer_has_saved", None)
        if self.saved_by_another_person is None:
            data.pop("saved_by_another_person", None)
        if self.code_block_warnings is None:
            data.pop("code_block_warnings", None)
        return data

    def set_effective_default_engine(self, engine: RunEngine | None) -> None:
        self.effective_default_engine = engine
        self._effective_default_engine_computed = True

    def set_original_created_by(self, created_by: str | None) -> None:
        self.original_created_by = created_by
        self._original_created_by_computed = True

    created_at: datetime
    modified_at: datetime
    deleted_at: datetime | None = None

    def get_output_parameter(self, label: str) -> OutputParameter | None:
        for block in get_all_blocks(self.workflow_definition.blocks):
            if block.label == label:
                return block.output_parameter
        return None

    def get_parameter(self, key: str) -> PARAMETER_TYPE | None:
        for parameter in self.workflow_definition.parameters:
            if parameter.key == key:
                return parameter
        return None


def add_save_notices(workflow: Workflow, warnings: list[CodeBlockWarning]) -> Workflow:
    """A copy carrying these notices after the ones it already has."""
    if not warnings:
        return workflow
    notices = [*(workflow.code_block_warnings or []), *(warning.model_dump() for warning in warnings)]
    return workflow.model_copy(update={"code_block_warnings": notices})


class WorkflowRun(BaseModel):
    workflow_run_id: str
    workflow_id: str
    workflow_permanent_id: str
    organization_id: str
    browser_session_id: str | None = None
    browser_profile_id: str | None = None
    browser_seed_source: BrowserSeedSource | None = None
    browser_sink_profile_id: str | None = None
    start_fresh_browser: bool | None = None
    reuse_browser_session: bool | None = None
    # Internal admission identity. It can contain routing inputs and must never enter API payloads.
    reuse_bound_key: str | None = Field(default=None, exclude=True)
    # Internal routing: the worker queue the run was dispatched to. Never an API field.
    task_queue: str | None = Field(default=None, exclude=True)
    setup_completed: bool = Field(default=True, exclude=True)
    # Digest of the definition the run was created against; the saved row can be overwritten in place later.
    workflow_definition_sha256: str | None = Field(default=None, exclude=True)
    debug_session_id: str | None = None
    status: WorkflowRunStatus
    attempt: int = Field(default=1, description="One-based number of the current workflow run attempt")
    retry_pending: bool = Field(
        default=False,
        description="Whether another attempt is scheduled for this workflow run",
    )
    next_attempt_at: datetime | None = Field(
        default=None,
        description="Timestamp when the next workflow run attempt is scheduled",
    )
    attempts: list[WorkflowRunAttempt] = Field(
        default_factory=list,
        description="Attempts recorded for this workflow run",
    )
    extra_http_headers: dict[str, str] | None = None
    cdp_connect_headers: dict[str, str] | None = None
    proxy_location: ProxyLocationInput = None
    webhook_callback_url: str | None = None
    webhook_failure_reason: str | None = None
    totp_verification_url: str | None = None
    totp_identifier: str | None = None
    otp_request_id: str | None = Field(default=None, exclude=True)
    waiting_for_verification_code: bool = Field(default=False, exclude=True)
    verification_code_identifier: str | None = Field(default=None, exclude=True)
    verification_code_polling_started_at: datetime | None = Field(default=None, exclude=True)
    failure_reason: str | None = None
    failure_category: list[dict[str, Any]] | None = None
    retried_from_workflow_run_id: str | None = None
    fallback_attempt: int | None = None
    parent_workflow_run_id: str | None = None
    workflow_title: str | None = None
    max_screenshot_scrolls: int | None = None
    max_elapsed_time_minutes: int | None = None
    browser_address: str | None = None
    run_with: str | None = None
    browser_type: str | None = None
    browser_settings: BrowserSettings | None = Field(
        default=None, description="Browser settings copied from the workflow version when the run was created"
    )
    browser_settings_receipt: BrowserSettingsReceipt | None = None
    script_run: ScriptRunResponse | None = None
    job_id: str | None = None
    depends_on_workflow_run_id: str | None = None
    sequential_key: str | None = None
    sequential_credential_id: str | None = None
    ai_fallback: bool | None = None
    code_gen: bool | None = None
    trigger_type: WorkflowRunTriggerType | None = None
    workflow_schedule_id: str | None = None
    ignore_inherited_workflow_system_prompt: bool = False
    copilot_session_id: str | None = Field(
        default=None,
        description="Deprecated: same value as `ember_session_id`.",
        json_schema_extra={"deprecated": True},
    )

    @computed_field(description="ID of the Ember chat that started this run, or null.")  # type: ignore[prop-decorator]
    @property
    def ember_session_id(self) -> str | None:
        return self.copilot_session_id

    # Internal actor marker used to recheck scoped-key grants before runtime secret access.
    requested_by: str | None = Field(default=None, exclude=True)
    created_by: str | None = Field(
        default=None, description="ID of the user who started the run, or `copilot`. `copilot` means Ember."
    )
    credits_used: int = 0
    cached_credits_used: int = 0
    # Set when a write to this run's row failed and the caller carried on, so a commit may have landed that this
    # object does not show. A model re-read from the row after the failure no longer carries it.
    _row_write_unconfirmed: bool = PrivateAttr(default=False)

    @field_validator("run_with", mode="before")
    @classmethod
    def _normalize_run_with(cls, v: str | None) -> str | None:
        """Normalize legacy values but preserve None (means 'inherit from workflow')."""
        if v is None:
            return None
        return normalize_run_with(v)

    @field_serializer("cdp_connect_headers")
    def _mask_cdp_connect_headers(self, headers: dict[str, str] | None) -> dict[str, str] | None:
        return mask_header_values(headers)

    @field_serializer("extra_http_headers")
    def _mask_extra_http_headers(self, headers: dict[str, str] | None) -> dict[str, str] | None:
        return mask_literal_header_values(headers)

    @field_serializer("status", when_used="json")
    def _serialize_status_for_reads(self, status: WorkflowRunStatus) -> WorkflowRunStatus:
        return workflow_run_status_for_reads(
            status=status,
            otp_request_id=self.otp_request_id,
            started_at=self.started_at,
        )

    # Every JSON payload of a run (list and detail routes, webhooks) omits bookkeeping and retracted guesses; in-process
    # readers keep the raw list, which the errors[] projection reads.
    @field_serializer("failure_category", when_used="json")
    def _public_failure_category(self, categories: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
        return customer_failure_category(categories)

    queued_at: datetime | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    created_at: datetime
    modified_at: datetime

    @property
    def is_debug_session(self) -> bool:
        return self.debug_session_id is not None

    @property
    def status_for_reads(self) -> WorkflowRunStatus:
        return workflow_run_status_for_reads(
            status=self.status,
            otp_request_id=self.otp_request_id,
            started_at=self.started_at,
        )

    @property
    def row_write_unconfirmed(self) -> bool:
        return self._row_write_unconfirmed

    def mark_row_write_unconfirmed(self) -> None:
        self._row_write_unconfirmed = True


# Stored when attempts of one run executed different definitions; it never equals a real digest.
MIXED_RUN_DEFINITION_DIGEST = "mixed"


def workflow_run_status_for_reads(
    *,
    status: WorkflowRunStatus,
    otp_request_id: str | None,
    started_at: datetime | None,
) -> WorkflowRunStatus:
    """Project a protected strict dispatch reservation as queued without changing its stored fence."""
    if status == WorkflowRunStatus.running and otp_request_id is not None and started_at is None:
        return WorkflowRunStatus.queued
    return status


def workflow_definition_sha256(definition: WorkflowDefinition) -> str:
    return hashlib.sha256(json.dumps(definition.model_dump(mode="json"), sort_keys=True).encode("utf-8")).hexdigest()


def start_hold_reason(
    *,
    sequential_key: str | None,
    depends_on_workflow_run_id: str | None,
    sequential_credential_id: str | None,
    reuse_admitted: bool,
) -> str:
    """Why a run may wait by design before it starts: a sequential lane, a dependency, or neither."""
    if sequential_key or sequential_credential_id or reuse_admitted:
        return "sequential"
    if depends_on_workflow_run_id:
        return "dependency"
    return "none"


def resolve_reuse_browser_session(*, run_override: bool | None, workflow_default: bool) -> bool:
    """Resolve browser-session reuse with the run override taking precedence."""
    return workflow_default if run_override is None else run_override


def should_acquire_reused_session(
    *,
    browser_session_id: str | None,
    start_fresh_browser: bool | None,
    run_override: bool | None,
    workflow_default: bool,
) -> bool:
    """Whether this run should acquire its workflow-bound browser session."""
    return (
        browser_session_id is None
        and not start_fresh_browser
        and resolve_reuse_browser_session(
            run_override=run_override,
            workflow_default=workflow_default,
        )
    )


def is_adaptive_caching_from_effective_state(
    *,
    workflow_run_with: str,
    run_run_with: str | None,
    code_version: int | None,
    adaptive_caching: bool,
) -> bool:
    """Compute adaptive caching from explicit workflow/run dispatch state.

    Uses code_version >= 2 as the primary check. Falls back to the legacy
    adaptive_caching bool for rows that haven't been backfilled yet
    (code_version is None).

    ``run_run_with`` is None when the run inherits from the workflow. This
    helper is shared by runtime and deploy-time cache-key resolution so the
    ``:v2`` suffix decision stays in one place.
    """
    run_with = normalize_run_with(run_run_with) if run_run_with is not None else normalize_run_with(workflow_run_with)
    if run_with == "agent":
        return False
    # run_with == "code": check code_version
    if run_with == "code":
        if code_version is not None:
            return code_version >= 2
        return adaptive_caching
    return False


def is_adaptive_caching(workflow: Workflow, workflow_run: WorkflowRun) -> bool:
    """Compute effective adaptive caching mode from run-level override or workflow setting."""
    return is_adaptive_caching_from_effective_state(
        workflow_run_with=workflow.run_with,
        run_run_with=workflow_run.run_with,
        code_version=workflow.code_version,
        adaptive_caching=workflow.adaptive_caching,
    )


class WorkflowRunParameter(BaseModel):
    workflow_run_id: str
    workflow_parameter_id: str
    value: bool | int | float | str | dict | list
    created_at: datetime


class WorkflowRunOutputParameter(BaseModel):
    workflow_run_id: str
    output_parameter_id: str
    value: dict[str, Any] | list | str | None
    created_at: datetime
    # The extracted information collected from the whole value at write time, itself capped.
    # Only a capping read may use it, since that read holds the capped copy in `value` and can
    # no longer walk every iteration; an uncapped reader has the whole value and must collect
    # from it. None means nothing was recorded, so every reader collects from `value`.
    precomputed_extracted_information: list[Any] | None = None


class WorkflowRunResponseBase(BaseModel):
    workflow_id: str
    workflow_run_id: str

    @computed_field(description="Alias of `workflow_id` (the agent's `wpid_` permanent ID).")  # type: ignore[prop-decorator]
    @property
    def agent_id(self) -> str:
        return self.workflow_id

    @computed_field(description="Alias of `workflow_run_id`.")  # type: ignore[prop-decorator]
    @property
    def agent_run_id(self) -> str:
        return self.workflow_run_id

    status: WorkflowRunStatus
    attempt: int = Field(default=1, description="One-based number of the current workflow run attempt")
    retry_pending: bool = Field(
        default=False,
        description="Whether another attempt is scheduled for this workflow run",
    )
    next_attempt_at: datetime | None = Field(
        default=None,
        description="Timestamp when the next workflow run attempt is scheduled",
    )
    attempts: list[WorkflowRunAttempt] = Field(
        default_factory=list,
        description="Attempts recorded for this workflow run",
    )
    failure_reason: str | None = None
    failure_category: list[dict[str, Any]] | None = None
    retried_from_workflow_run_id: str | None = None
    retried_by_workflow_run_id: str | None = None
    proxy_location: ProxyLocationInput = None
    webhook_callback_url: str | None = None
    webhook_failure_reason: str | None = None
    totp_verification_url: str | None = None
    totp_identifier: str | None = None
    # Only for the app's run page, and only while the run waits, so webhooks and other answers stay as they are.
    waiting_for_verification_code: bool = Field(default=False, exclude_if=lambda waiting: not waiting)
    verification_code_identifier: str | None = Field(default=None, exclude_if=lambda value: value is None)
    verification_code_polling_started_at: datetime | None = Field(default=None, exclude_if=lambda value: value is None)
    extra_http_headers: dict[str, str] | None = None
    cdp_connect_headers: dict[str, str] | None = None
    queued_at: datetime | None = None
    queued_reason: str | None = Field(
        default=None, description="What a queued run is waiting on before it can start, when known."
    )
    started_at: datetime | None = None
    finished_at: datetime | None = None
    created_at: datetime
    modified_at: datetime
    parameters: dict[str, Any]
    screenshot_urls: list[str] | None = None
    recording_url: str | None = None
    recording_urls: list[str] | None = None
    recording_archived: bool = False
    downloaded_files: list[FileInfo] | None = None
    downloaded_file_urls: list[str] | None = None
    outputs: dict[str, Any] | None = None
    total_steps: int | None = None
    total_cost: float | None = Field(
        default=None,
        description=(
            "Estimated workflow-run cost as the list-price value of credits consumed "
            "(credits x list credit rate), not the amount invoiced; enterprise contract "
            "pricing and legacy billing may differ. Null when cost is unavailable."
        ),
    )
    credits_used: int = 0
    cached_credits_used: int = 0
    task_v2: TaskV2 | None = None
    workflow_title: str | None = None
    copilot_session_id: str | None = Field(
        default=None,
        description="Deprecated: same value as `ember_session_id`.",
        json_schema_extra={"deprecated": True},
    )

    @computed_field(description="ID of the Ember chat that started this run, or null.")  # type: ignore[prop-decorator]
    @property
    def ember_session_id(self) -> str | None:
        return self.copilot_session_id

    browser_session_id: str | None = None
    browser_profile_id: str | None = None
    browser_seed_source: BrowserSeedSource | None = None
    browser_sink_profile_id: str | None = None
    max_screenshot_scrolls: int | None = None
    browser_address: str | None = None
    run_with: str = "agent"
    browser_type: str | None = None
    script_run: ScriptRunResponse | None = None
    script_id: str | None = None
    errors: list[dict[str, Any]] | None = None

    @field_validator("run_with", mode="before")
    @classmethod
    def _normalize_run_with(cls, v: str | None) -> str:
        return normalize_run_with(v)

    @field_serializer("cdp_connect_headers")
    def _mask_cdp_connect_headers(self, headers: dict[str, str] | None) -> dict[str, str] | None:
        return mask_header_values(headers)

    @field_serializer("extra_http_headers")
    def _mask_extra_http_headers(self, headers: dict[str, str] | None) -> dict[str, str] | None:
        return mask_literal_header_values(headers)


class WorkflowRunStartedBy(BaseModel):
    title: str
    detail: str | None = None


class WorkflowRunWithWorkflowResponse(WorkflowRunResponseBase):
    workflow: Workflow
    started_by: WorkflowRunStartedBy | None = Field(default=None, exclude_if=lambda value: value is None)
    # An agent above this run has an input marked redacted or secret, or it is not known whether one has.
    marked_input_above: bool = True

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Any, Literal, Type, TypeVar

import structlog
from pydantic import BaseModel, ConfigDict, Field

from skyvern.errors.errors import UserDefinedError
from skyvern.utils.action_redaction import redact_action_payload_for_log, redact_input_text_payload_for_log
from skyvern.webeye.actions.action_types import ActionType

LOG = structlog.get_logger()
T = TypeVar("T", bound="Action")


class CaptchaType(StrEnum):
    TEXT_CAPTCHA = "text_captcha"
    RECAPTCHA = "recaptcha"
    HCAPTCHA = "hcaptcha"
    MTCAPTCHA = "mtcaptcha"
    FUNCAPTCHA = "funcaptcha"
    CLOUDFLARE = "cloudflare"
    OTHER = "other"


class ActionStatus(StrEnum):
    pending = "pending"
    skipped = "skipped"
    failed = "failed"
    completed = "completed"


class TelInputStrategy(StrEnum):
    legacy_sequential = "legacy_sequential"
    formatted_sequential = "formatted_sequential"
    sequential_national = "sequential_national"
    atomic_national = "atomic_national"
    atomic_e164 = "atomic_e164"


class TelInputOutcome(BaseModel):
    flag_enabled: bool
    final_element_id: str
    strategy: TelInputStrategy
    expected_digit_count: int
    actual_digit_count: int | None = None
    browser_valid: bool | None = None
    attempt_count: int
    retargeted: bool


class TargetBox(BaseModel):
    """A place on a picture, in the picture's own pixels."""

    x: int
    y: int
    width: int
    height: int


class SelectOption(BaseModel):
    label: str | None = None
    value: str | None = None
    index: int | None = None

    def __repr__(self) -> str:
        return f"SelectOption(label={self.label}, value={self.value}, index={self.index})"


class VerificationStatus(StrEnum):
    """Status of user goal verification."""

    complete = "complete"  # Goal achieved successfully
    terminate = "terminate"  # Goal cannot be achieved, stop trying
    continue_step = "continue"  # Goal not yet achieved, continue with more steps


class CompleteVerifyResult(BaseModel):
    # New field: explicit status with three options (used when experiment is enabled)
    status: VerificationStatus | None = None

    # Legacy fields: for backward compatibility (used when experiment is disabled)
    user_goal_achieved: bool = False
    should_terminate: bool = False

    thoughts: str
    page_info: str | None = None
    failure_categories: list[dict] = []

    def __repr__(self) -> str:
        if self.status:
            return f"CompleteVerifyResult(status={self.status}, thoughts={self.thoughts}, page_info={self.page_info})"
        return f"CompleteVerifyResult(thoughts={self.thoughts}, user_goal_achieved={self.user_goal_achieved}, should_terminate={self.should_terminate}, page_info={self.page_info})"

    @property
    def is_complete(self) -> bool:
        """True if goal was achieved (supports both new and legacy formats)."""
        if self.status:
            return self.status == VerificationStatus.complete
        return self.user_goal_achieved

    @property
    def is_terminate(self) -> bool:
        """True if task should terminate (supports both new and legacy formats)."""
        if self.status:
            return self.status == VerificationStatus.terminate
        return self.should_terminate

    @property
    def is_continue(self) -> bool:
        """True if task should continue (supports both new and legacy formats)."""
        if self.status:
            return self.status == VerificationStatus.continue_step
        return not self.user_goal_achieved and not self.should_terminate


class InputOrSelectContext(BaseModel):
    intention: str | None = None
    field: str | None = None
    is_required: bool | None = None
    is_search_bar: bool | None = None  # don't trigger custom-selection logic when it's a search bar
    is_location_input: bool | None = None  # address input usually requires auto completion
    is_date_related: bool | None = None  # date picker mini agent requires some special logic
    date_format: str | None = None
    is_text_captcha: bool | None = None

    def __repr__(self) -> str:
        return f"InputOrSelectContext(field={self.field}, is_required={self.is_required}, is_search_bar={self.is_search_bar}, is_location_input={self.is_location_input}, is_date_related={self.is_date_related}, date_format={self.date_format}, is_text_captcha={self.is_text_captcha}, intention={self.intention})"


class ClickContext(BaseModel):
    thought: str | None = None
    single_option_click: bool | None = None
    # Level-triggered toggle intent set by the planner: True = leave the control
    # selected/checked/on, False = leave it unselected/unchecked/off, None = ordinary
    # edge-triggered click. Old persisted actions and absent field decode to None.
    desired_state: bool | None = None


# Stamp on Task V3-persisted action rows. Their `reasoning` is the whole TURN's text, shared by
# every action of the round — readers that assume per-action reasoning (cached-script prompt
# inference) must key off this stamp and skip it. The literal prefix is also parsed by the frontend
# (skyvern-frontend/src/routes/workflows/workflowBlockUtils.ts `taskV3CallText`), which cannot import
# it across the OSS boundary, so changing the string is a cross-repo change.
TASK_V3_ACTION_DESCRIPTION_PREFIX = "task_v3 "


def reasoning_is_turn_scoped(description: str | None) -> bool:
    return bool(description) and str(description).startswith(TASK_V3_ACTION_DESCRIPTION_PREFIX)


class Action(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    action_type: ActionType
    status: ActionStatus = ActionStatus.pending
    action_id: str | None = None
    source_action_id: str | None = None
    organization_id: str | None = None
    workflow_run_id: str | None = None
    task_id: str | None = None
    step_id: str | None = None
    step_order: int | None = None
    action_order: int | None = None
    confidence_float: float | None = None
    description: str | None = None
    reasoning: str | None = None
    intention: str | None = None
    response: str | None = None
    element_id: Annotated[str, Field(coerce_numbers_to_str=True)] | None = None
    skyvern_element_hash: str | None = None
    skyvern_element_data: dict[str, Any] | None = None
    screenshot_artifact_id: str | None = None
    tool_call_id: str | None = None
    xpath: str | None = None

    # The pressed thing or filled field, and the picture it is on. Both or neither: no place unless it is certain.
    target_box: TargetBox | None = None
    target_screenshot_artifact_id: str | None = None

    # DecisiveAction (CompleteAction, TerminateAction) fields
    errors: list[UserDefinedError] | None = None
    # Explicit signal that this action's user-defined errors should bypass step retry.
    terminal_user_errors: bool = False
    data_extraction_goal: str | None = None
    output: dict[str, Any] | list | str | None = None

    # WebAction fields
    file_name: str | None = None
    file_url: str | None = None
    download_url: str | None = Field(default=None, description="Origin URL recorded by a download action.")
    download: bool | None = None
    download_triggered: bool | None = None  # Whether a download was triggered by this action
    downloaded_files: list[str] | None = None  # List of file names downloaded by this action
    is_upload_file_tag: bool | None = None
    text: str | None = None
    input_or_select_context: InputOrSelectContext | None = None
    option: SelectOption | None = None
    is_checked: bool | None = None
    verified: bool = False
    click_context: ClickContext | None = None

    # TOTP timing information for multi-field TOTP sequences
    totp_timing_info: dict[str, Any] | None = None

    # flag indicating whether the action requires mini-agent mode
    has_mini_agent: bool | None = None

    # When True, the auto-completion Tab hack is skipped because a follow-up
    # action in the same batch targets the same element or presses a key (e.g. Enter).
    # Pressing Tab would move focus away and break that next action.
    skip_auto_complete_tab: bool = False

    # Transient (never serialized): set per-step by the agent loop when this INPUT_TEXT's next
    # batched action would clobber an in-action combobox selection.
    stop_batch_after_dropdown_select: bool = Field(default=False, exclude=True)

    # Transient (never serialized): opts an INPUT_TEXT into the type-to-filter path for a wrapper-marked
    # combobox. Lives on the base Action (like the flags above) because handle_input_text_action runs with
    # hydrated/replayed base Action objects, not only InputTextAction — reading it must never raise.
    prefilter_typeahead: bool = Field(default=False, exclude=True)

    tel_input_outcome: TelInputOutcome | None = Field(default=None, exclude=True)

    # Transient (never serialized): the observation epoch this action was planned under (SKY-12874).
    # It must not reach the database — an epoch is run-local, so a value read back from a stored row
    # could collide with a live run's counter and make a stale action look freshly observed.
    observation_epoch: int | None = Field(default=None, exclude=True)

    # Transient (never serialized): digest of the element hashes the observation covered. The epoch
    # above is positional and a stray integer can match it by luck; this cannot, so provenance is
    # bound to what was actually seen rather than to a counter's value.
    observation_digest: str | None = Field(default=None, exclude=True)

    started_at: datetime | None = None
    finished_at: datetime | None = None
    created_at: datetime | None = None
    modified_at: datetime | None = None
    created_by: str | None = None

    def __repr__(self) -> str:
        return (
            f"{self.__class__.__name__}("
            f"action_type={self.action_type}, "
            f"element_id={self.element_id}, "
            f"action_id={self.action_id}, "
            f"status={self.status}"
            f")"
        )

    def set_has_mini_agent(self) -> None:
        """
        Set the has_mini_agent flag to True if any mini-agent is involved when handling the action.
        """
        self.has_mini_agent = True

    @classmethod
    def validate(cls: Type[T], value: Any) -> T:
        if isinstance(value, dict):
            action_type = value["action_type"]

            if action_type is ActionType.CLICK:
                return ClickAction.model_validate(value)
            elif action_type is ActionType.INPUT_TEXT:
                return InputTextAction.model_validate(value)
            elif action_type is ActionType.UPLOAD_FILE:
                return UploadFileAction.model_validate(value)
            elif action_type is ActionType.DOWNLOAD_FILE:
                return DownloadFileAction.model_validate(value)
            elif action_type is ActionType.NULL_ACTION:
                return NullAction.model_validate(value)
            elif action_type is ActionType.TERMINATE:
                return TerminateAction.model_validate(value)
            elif action_type is ActionType.COMPLETE:
                return CompleteAction.model_validate(value)
            elif action_type is ActionType.SELECT_OPTION:
                return SelectOptionAction.model_validate(value)
            elif action_type is ActionType.CHECKBOX:
                return CheckboxAction.model_validate(value)
            elif action_type is ActionType.WAIT:
                return WaitAction.model_validate(value)
            elif action_type is ActionType.SOLVE_CAPTCHA:
                return SolveCaptchaAction.model_validate(value)
            elif action_type is ActionType.RELOAD_PAGE:
                return ReloadPageAction.model_validate(value)
            elif action_type is ActionType.GOTO_URL:
                return GotoUrlAction.model_validate(value)
            elif action_type is ActionType.GO_BACK:
                return GoBackAction.model_validate(value)
            elif action_type is ActionType.GO_FORWARD:
                return GoForwardAction.model_validate(value)
            elif action_type is ActionType.CLOSE_PAGE:
                return ClosePageAction.model_validate(value)
            elif action_type is ActionType.NEW_TAB:
                return NewTabAction.model_validate(value)
            elif action_type is ActionType.SWITCH_TAB:
                return SwitchTabAction.model_validate(value)
            elif action_type is ActionType.EXECUTE_JS:
                return ExecuteJsAction.model_validate(value)
            else:
                raise ValueError(f"Unsupported action type: {action_type}")
        else:
            raise ValueError("Invalid action data")

    def get_xpath(self) -> str | None:
        if self.xpath:
            return self.xpath
        if not self.skyvern_element_data:
            return None
        if "xpath" in self.skyvern_element_data:
            return self.skyvern_element_data["xpath"]
        return None


class ActionTarget(BaseModel):
    """The element that a Task V3 action was on. Both are None where the run could not tell."""

    name: str | None = None
    kind: str | None = None


class WebAction(Action):
    element_id: Annotated[str, Field(coerce_numbers_to_str=True)]
    # None on a row that does not say.
    target: ActionTarget | None = None


class DecisiveAction(Action):
    errors: list[UserDefinedError] = []


# TODO: consider to implement this as a WebAction in the future
class ReloadPageAction(Action):
    action_type: ActionType = ActionType.RELOAD_PAGE


class ClosePageAction(Action):
    action_type: ActionType = ActionType.CLOSE_PAGE
    # When set, close the open tab at this index in the open-tabs list instead of the current tab.
    tab_index: int | None = None
    # Set only when the agent synthesized this close to recover from a dead blank working page.
    # Persists into action_json via model_dump; gates recovery rechecks, completed-step guards, and
    # cached-script support checks.
    is_internal_recovery: bool = False


class NewTabAction(Action):
    action_type: ActionType = ActionType.NEW_TAB
    url: str


class SwitchTabAction(Action):
    action_type: ActionType = ActionType.SWITCH_TAB
    tab_index: int


class ClickAction(WebAction):
    action_type: ActionType = ActionType.CLICK
    file_url: str | None = None
    download: bool = False
    x: int | None = None
    y: int | None = None
    button: str = "left"
    # normal click: 1, double click: 2, triple click: 3
    repeat: int = 1
    # As the computer tool sent them, such as "ctrl".
    held_keys: str | None = None
    # Whether it sent the form that was filled before it. None on a row that does not say.
    sent_form: bool | None = None

    def __repr__(self) -> str:
        return f"ClickAction(element_id={self.element_id}, file_url={self.file_url}, download={self.download}, x={self.x}, y={self.y}, button={self.button}, repeat={self.repeat}, tool_call_id={self.tool_call_id})"


# In `field_type` of a row whose field could not be read.
UNREAD_FIELD_TYPE = "unread"


class InputTextAction(WebAction):
    action_type: ActionType = ActionType.INPUT_TEXT
    text: str
    # The type of the field that took the text, such as "password". None on a row that does not say.
    field_type: str | None = None
    # Whether Enter followed the text in the same call, which sends the form. None on a row that does not say.
    sent_form: bool | None = None
    totp_code_required: bool = False
    totp_identifier: str | None = None
    totp_url: str | None = None

    def __repr__(self) -> str:
        payload = redact_input_text_payload_for_log(
            {
                "action_type": self.action_type,
                "text": self.text,
                "totp_code_required": self.totp_code_required,
                "totp_timing_info": self.totp_timing_info,
                "totp_identifier": self.totp_identifier,
                "totp_url": self.totp_url,
            },
            value_key="text",
        )
        return (
            f"InputTextAction(element_id={self.element_id}, text={payload['text']}, "
            f"context={self.input_or_select_context}, tool_call_id={self.tool_call_id})"
        )

    def __str__(self) -> str:
        return self.__repr__()


class PasteTextAction(WebAction):
    action_type: ActionType = ActionType.PASTE_TEXT
    text: str

    def __repr__(self) -> str:
        payload = redact_action_payload_for_log({"action_type": self.action_type, "text": self.text})
        return (
            f"PasteTextAction(element_id={self.element_id}, text={payload['text']}, tool_call_id={self.tool_call_id})"
        )

    def __str__(self) -> str:
        return self.__repr__()


class UploadFileAction(WebAction):
    action_type: ActionType = ActionType.UPLOAD_FILE
    file_url: str
    is_upload_file_tag: bool = True

    def __repr__(self) -> str:
        return f"UploadFileAction(element_id={self.element_id}, file={self.file_url}, is_upload_file_tag={self.is_upload_file_tag})"


# This action is deprecated in 'extract-actions' prompt. Only used for the download action triggered by the code.
class DownloadFileAction(Action):
    action_type: ActionType = ActionType.DOWNLOAD_FILE
    download: bool = True
    file_name: str
    byte: Annotated[bytes | None, Field(exclude=True)] = None  # bytes data

    def __repr__(self) -> str:
        return f"DownloadFileAction(file_name={self.file_name}, download_url={self.download_url}, has_byte={self.byte is not None})"


class NullAction(Action):
    action_type: ActionType = ActionType.NULL_ACTION


class SolveCaptchaAction(Action):
    action_type: ActionType = ActionType.SOLVE_CAPTCHA
    captcha_type: CaptchaType | None = None


class SelectOptionAction(WebAction):
    action_type: ActionType = ActionType.SELECT_OPTION
    option: SelectOption
    # Whether the picked option holds a hidden value, also in a name that ``option`` lacks. None on a row that does not
    # say.
    holds_hidden_value: bool | None = None
    download: bool = False

    def __repr__(self) -> str:
        return f"SelectOptionAction(element_id={self.element_id}, option={self.option}, context={self.input_or_select_context}, download={self.download})"


###
# This action causes more harm than it does good.
# It frequently mis-behaves, or gets stuck in click loops.
# Treating checkbox actions as click actions seem to perform way more reliably
# Developers who tried this and failed: 2 (Suchintan and Shu 😂)
###
class CheckboxAction(WebAction):
    action_type: ActionType = ActionType.CHECKBOX
    is_checked: bool

    def __repr__(self) -> str:
        return f"CheckboxAction(element_id={self.element_id}, is_checked={self.is_checked})"


class WaitAction(Action):
    action_type: ActionType = ActionType.WAIT
    seconds: int = 20


class HoverAction(WebAction):
    action_type: ActionType = ActionType.HOVER
    hold_seconds: float = 0.0


class TerminateAction(DecisiveAction):
    action_type: ActionType = ActionType.TERMINATE
    failure_categories: list[dict] = []


class CompleteAction(DecisiveAction):
    action_type: ActionType = ActionType.COMPLETE
    verified: bool = False
    data_extraction_goal: str | None = None


class ExtractAction(Action):
    action_type: ActionType = ActionType.EXTRACT
    data_extraction_goal: str | None = None
    data_extraction_schema: dict[str, Any] | list | str | None = None


class ScrollAction(Action):
    action_type: ActionType = ActionType.SCROLL
    x: int | None = None
    y: int | None = None
    scroll_x: int | None = None
    scroll_y: int | None = None


class KeypressAction(Action):
    action_type: ActionType = ActionType.KEYPRESS
    keys: list[str] = []
    hold: bool = False
    duration: int = 0
    repeat: int = 1
    # Whether it sent the form that was filled before it. None on a row that does not say.
    sent_form: bool | None = None


class GotoUrlAction(Action):
    action_type: ActionType = ActionType.GOTO_URL
    url: str
    is_magic_link: bool = False  # if True, shouldn't go to url directly when replaying the cache


class GoBackAction(Action):
    action_type: ActionType = ActionType.GO_BACK


class GoForwardAction(Action):
    action_type: ActionType = ActionType.GO_FORWARD


class MoveAction(Action):
    action_type: ActionType = ActionType.MOVE
    x: int | None = None
    y: int | None = None


class DragAction(Action):
    action_type: ActionType = ActionType.DRAG
    start_x: int | None = None
    start_y: int | None = None
    path: list[tuple[int, int]] = Field(default_factory=list, max_length=1_000)
    # None on a row that does not say.
    target: ActionTarget | None = None


class VerificationCodeAction(Action):
    action_type: ActionType = ActionType.VERIFICATION_CODE
    verification_code: str


class LeftMouseAction(Action):
    action_type: ActionType = ActionType.LEFT_MOUSE
    direction: Literal["down", "up"]
    x: int | None = None
    y: int | None = None


class ExecuteJsAction(Action):
    action_type: ActionType = ActionType.EXECUTE_JS
    js_code: str


ACTION_TYPE_TO_CLASS: dict[str, type[Action]] = {
    ActionType.CLICK: ClickAction,
    ActionType.INPUT_TEXT: InputTextAction,
    ActionType.PASTE_TEXT: PasteTextAction,
    ActionType.UPLOAD_FILE: UploadFileAction,
    ActionType.DOWNLOAD_FILE: DownloadFileAction,
    ActionType.NULL_ACTION: NullAction,
    ActionType.TERMINATE: TerminateAction,
    ActionType.COMPLETE: CompleteAction,
    ActionType.SELECT_OPTION: SelectOptionAction,
    ActionType.CHECKBOX: CheckboxAction,
    ActionType.WAIT: WaitAction,
    ActionType.HOVER: HoverAction,
    ActionType.SOLVE_CAPTCHA: SolveCaptchaAction,
    ActionType.RELOAD_PAGE: ReloadPageAction,
    ActionType.CLOSE_PAGE: ClosePageAction,
    ActionType.NEW_TAB: NewTabAction,
    ActionType.SWITCH_TAB: SwitchTabAction,
    ActionType.EXTRACT: ExtractAction,
    ActionType.SCROLL: ScrollAction,
    ActionType.KEYPRESS: KeypressAction,
    ActionType.MOVE: MoveAction,
    ActionType.DRAG: DragAction,
    ActionType.VERIFICATION_CODE: VerificationCodeAction,
    ActionType.LEFT_MOUSE: LeftMouseAction,
    ActionType.GOTO_URL: GotoUrlAction,
    ActionType.GO_BACK: GoBackAction,
    ActionType.GO_FORWARD: GoForwardAction,
    ActionType.EXECUTE_JS: ExecuteJsAction,
}


class ScrapeResult(BaseModel):
    """
    Scraped response from a webpage, including:
    1. JSON representation of what the user is seeing
    """

    scraped_data: dict[str, Any] | list | str | None

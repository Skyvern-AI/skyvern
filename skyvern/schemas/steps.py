from __future__ import annotations

from typing import Any, Literal, cast

from pydantic import BaseModel, Field, SerializerFunctionWrapHandler, model_serializer

from skyvern.errors.errors import UserDefinedError
from skyvern.exceptions import (
    BrowserSessionDegraded,
    FailedToParseActionInstruction,
    MissingBrowserStatePage,
    ScreenshotTargetClosed,
)
from skyvern.utils.action_redaction import redact_action_for_log
from skyvern.webeye.actions.action_types import ActionType
from skyvern.webeye.actions.actions import Action, ActionStatus
from skyvern.webeye.actions.responses import ActionAbort, ActionResult


class BrowserMetadata(BaseModel):
    website_url: str | None = None


class StepToolCall(BaseModel):
    """One tool call the model made in a Task V3 turn. Names, outcomes and timings only: arguments and
    results carry end-user data."""

    tool: str
    # `refused`: the tool itself refused. `skipped`: the loop never dispatched it -- a budget, a cancellation, an
    # earlier failure in the same batch, or a refusal the loop answered before dispatch.
    status: Literal["ok", "error", "refused", "skipped"]
    duration_seconds: float | None = None
    billable: bool = False


class StepPageDom(BaseModel):
    """The page a Task V3 turn started from: stored in the turn's archive, the same as an earlier turn's stored page
    (`artifact_id` names that copy), or skipped for `reason`."""

    status: Literal["stored", "deduped", "skipped"]
    artifact_id: str | None = None
    reason: str | None = None


class PageStillLoading(BaseModel):
    """A code step went on after these seconds although these requests of its page had no answer."""

    seconds: float
    requests: list[str] = []


class AgentStepOutput(BaseModel):
    """
    Output of the agent step, this is recorded in the database.
    """

    # Will be deprecated once we move to the new format below
    action_results: list[ActionResult] | None = None
    # Nullable for backwards compatibility, once backfill is done, this won't be nullable anymore
    actions_and_results: list[tuple[Action, list[ActionResult]]] | None = None
    errors: list[UserDefinedError] = []
    # Explicit no-retry signal; historical/plain errors still use the normal retry budget.
    terminal_user_errors: bool = False
    browser_metadata: BrowserMetadata | None = None
    step_exception: str | None = None
    # Internal evidence is persisted by to_database_output and omitted from task API step output.
    target_site_failure_status: int | None = Field(default=None, exclude=True)
    target_site_action: tuple[str, int] | None = Field(default=None, exclude=True)
    start_url_site_failure_status: int | None = Field(default=None, exclude=True)
    # Digests of the normalized files already present when the failing action began.
    target_site_download_baseline: list[str] | None = Field(default=None, exclude=True)
    instruction_failure: bool = Field(default=False, exclude=True)
    page_still_loading: PageStillLoading | None = Field(default=None, exclude=True)
    # Task V3 turn steps only: how long the turn's model call took (retries included) and what it called.
    llm_seconds: float | None = None
    tool_calls: list[StepToolCall] | None = None
    page_dom: StepPageDom | None = None
    # Computer use agent steps only: the turn's model request, serialized, and the images in it.
    llm_request_bytes: int | None = None
    llm_request_images: int | None = None

    def blocks_target_site_error(self) -> bool:
        return self.instruction_failure or self.step_exception in {
            BrowserSessionDegraded.__name__,
            FailedToParseActionInstruction.__name__,
            MissingBrowserStatePage.__name__,
            ScreenshotTargetClosed.__name__,
            "CancelledError",
        }

    def last_browser_action(self) -> tuple[Action, list[ActionResult]] | None:
        for action, results in reversed(self.actions_and_results or []):
            if action.status == ActionStatus.skipped or action.action_type in {
                ActionType.COMPLETE,
                ActionType.TERMINATE,
                ActionType.WAIT,
                ActionType.NULL_ACTION,
                ActionType.EXTRACT,
            }:
                continue
            if any(
                result.target_site_failure_status is not None
                or result.downloaded_files
                or (result.success and not isinstance(result, ActionAbort) and not result.desired_state_reached)
                for result in results
            ):
                return action, results
        return None

    def observed_target_site_failure(self) -> int | None:
        if "target_site_failure_status" in self.model_fields_set:
            return self.target_site_failure_status
        if (effect := self.last_browser_action()) and not any(result.downloaded_files for result in effect[1]):
            return effect[1][-1].target_site_failure_status
        return None

    def to_database_output(self) -> dict[str, Any]:
        output = self.model_dump(exclude_none=True)
        status = self.observed_target_site_failure()
        if status is not None or "target_site_failure_status" in self.model_fields_set:
            output["target_site_failure_status"] = status
            if self.target_site_action is not None:
                output["target_site_action"] = self.target_site_action
            if status is not None and self.target_site_download_baseline is not None:
                output["target_site_download_baseline"] = self.target_site_download_baseline
        if self.instruction_failure:
            output["instruction_failure"] = True
        if "start_url_site_failure_status" in self.model_fields_set:
            output["start_url_site_failure_status"] = self.start_url_site_failure_status
        if self.page_still_loading is not None:
            output["page_still_loading"] = self.page_still_loading.model_dump()
        return output

    @model_serializer(mode="wrap")
    def serialize_model(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        payload = cast(dict[str, Any], handler(self))
        if self.actions_and_results is None:
            return payload

        serialized_pairs = payload.get("actions_and_results") or []
        redacted_pairs = []
        for (action, _), (_, serialized_results) in zip(self.actions_and_results, serialized_pairs, strict=True):
            redacted_pairs.append((redact_action_for_log(action), serialized_results))
        payload["actions_and_results"] = redacted_pairs
        return payload

    def __repr__(self) -> str:
        return f"AgentStepOutput({self.model_dump()})"

    def __str__(self) -> str:
        return self.__repr__()

from __future__ import annotations

from collections.abc import Mapping
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

BuildTestConnectFailureState = Literal[
    "already_closed",
    "provisioning_unavailable",
    "cdp_connect_failed",
    "browser_not_obtained",
    "browser_access_refused",
    "browser_capture_failed",
    "occupied",
    "billing_credit_admission_refusal",
    "fixed_ip_incompatible",
    "browser_requirement_unavailable",
    "saved_profile_unresolved",
    "saved_profile_not_applied",
    "unsaved_browser_profile_pick",
    "browser_start_capacity",
]
_NO_RETRY_STATES = (
    "browser_access_refused",
    "billing_credit_admission_refusal",
    "fixed_ip_incompatible",
    "browser_requirement_unavailable",
    "saved_profile_unresolved",
    "saved_profile_not_applied",
    "unsaved_browser_profile_pick",
)

SUPERSEDED_BY_NEWER_TEST_REASON = "Stopped because a newer test in this chat took over the browser."
BROWSER_TOOLS_UNAVAILABLE_ERROR = "Browser tools are unavailable on this turn."
SELECTED_BROWSER_NOT_REPLACED_ERROR = (
    "This chat switched to a running browser with use_browser_session, and it is not usable now. No other browser "
    "opens in its place; use_browser_session switches to another browser, or back to the Studio browser."
)


def is_verbatim_browser_denial(diagnostic: str) -> bool:
    return diagnostic == BROWSER_TOOLS_UNAVAILABLE_ERROR or diagnostic.startswith(SELECTED_BROWSER_NOT_REPLACED_ERROR)


class BuildTestConnectFailure(BaseModel):
    """Typed browser-acquisition stop and only the identities created before it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    state: BuildTestConnectFailureState
    workflow_run_id: str | None = None
    workflow_run_block_id: str | None = None
    task_id: str | None = None
    browser_session_id: str | None = None
    occupier_run_id: str | None = None
    diagnostic: str | None = None
    retry_action: Literal["test_end_to_end"] | None = "test_end_to_end"
    # Absent rather than null outside a capacity refusal, so other states' explicit-null dumps keep their shape.
    starting_sessions: int | None = Field(default=None, exclude_if=lambda value: value is None)
    max_starting_sessions: int | None = Field(default=None, exclude_if=lambda value: value is None)
    retry_after_seconds: int | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="before")
    @classmethod
    def default_no_retry_states(cls, data: object) -> object:
        # Dumps with exclude_none drop retry_action=None, which would revalidate to the retryable default.
        if isinstance(data, Mapping) and "retry_action" not in data and data.get("state") in _NO_RETRY_STATES:
            return {**data, "retry_action": None}
        return data

    @model_validator(mode="after")
    def validate_retry_and_identity(self) -> BuildTestConnectFailure:
        capacity = (self.starting_sessions, self.max_starting_sessions, self.retry_after_seconds)
        carried = sum(value is not None for value in capacity)
        if carried != (len(capacity) if self.state == "browser_start_capacity" else 0):
            raise ValueError("only a browser start capacity refusal carries, and must carry, its capacity facts")
        if self.state == "billing_credit_admission_refusal":
            identities = (
                self.workflow_run_id,
                self.workflow_run_block_id,
                self.task_id,
                self.browser_session_id,
                self.occupier_run_id,
                self.diagnostic,
            )
            if self.retry_action is not None or any(value is not None for value in identities):
                raise ValueError("billing credit admission refusal cannot carry a retry or browser/run identity")
        elif self.state in _NO_RETRY_STATES:
            if self.retry_action is not None:
                raise ValueError(f"{self.state} cannot carry a retry action")
        elif self.retry_action != "test_end_to_end":
            raise ValueError("retryable browser acquisition failures require test_end_to_end")
        return self


FIXED_IP_RECOVERY = (
    "To continue, set the workflow's proxy location to a US location, or use a saved login without a fixed IP."
)


def build_test_connect_failure_sentence(failure: BuildTestConnectFailure) -> str:
    """A run id means the session was lost after the run started, so the operator must not be
    pointed at provisioning."""
    if failure.diagnostic is not None and is_verbatim_browser_denial(failure.diagnostic):
        return failure.diagnostic
    if failure.state == "billing_credit_admission_refusal":
        return (
            "Build test did not start because credits are exhausted. "
            "No browser or run started. Upgrade your plan in Billing."
        )
    if failure.state == "fixed_ip_incompatible":
        return (
            "Build test did not start. The selected browser infrastructure cannot use the requested fixed IP "
            f"with these browser settings. {FIXED_IP_RECOVERY}"
        )
    if failure.state == "browser_requirement_unavailable":
        return f"Build test did not start: no available browser can start a session with {failure.diagnostic}."
    if failure.state == "saved_profile_unresolved":
        return (
            "Build test did not start: looking up the saved browser profile this workflow would load failed with "
            "an error, so no signed-out run was attempted in its place."
        )
    if failure.state == "saved_profile_not_applied":
        return (
            "Build test did not start: the test browser could not be confirmed to have loaded the workflow's saved "
            "browser profile, so no signed-out run was attempted in its place."
        )
    if failure.state == "unsaved_browser_profile_pick":
        return (
            "Build test did not start: this proposal changes the workflow's browser profile, and a test can load a "
            "newly picked profile only after the proposal is accepted. No run was started. "
            "Reason codes: unsaved_browser_profile_pick."
        )
    if failure.state == "browser_start_capacity":
        return (
            f"No browser session started: {failure.starting_sessions} Ember browser sessions are already starting "
            f"for this organization, which is its limit of {failure.max_starting_sessions}. The capacity check "
            f"suggests retrying after {failure.retry_after_seconds} seconds."
        )
    if failure.state == "occupied":
        holder = f" ({failure.occupier_run_id})" if failure.occupier_run_id else ""
        return (
            f"Build-test browser session is still held by another run{holder}, so this test was not started: "
            "retry in a fresh session."
        )
    if failure.state == "browser_not_obtained":
        return "The test run started, but its browser was not obtained, so the Code block did not run."
    if failure.state == "browser_capture_failed":
        return "The test run started, but its browser's download capture failed, so the Code block did not run."
    if failure.state == "browser_access_refused":
        return (
            "The test run started, but this run is not allowed to use the browser's saved credentials or profile, "
            "so the Code block did not run."
        )
    if failure.workflow_run_id:
        return (
            "The test run started, but its browser was lost before any block ran, so nothing was tested. "
            "Trying again in a fresh browser may work."
        )
    if failure.state == "provisioning_unavailable":
        return (
            "Build test did not start: no test browser was ready in time. This was a problem on Skyvern's side, "
            "not with the workflow or the account's credits. No run started. Trying again may work."
        )
    if failure.state == "cdp_connect_failed":
        return (
            "Build test did not start: Skyvern could not connect to the test browser. This was a problem on "
            "Skyvern's side, not with the workflow or the account's credits. No run started. Trying again may work."
        )
    return (
        "Build test did not start: the test browser had already closed. No run started. "
        "Trying again in a fresh browser may work."
    )

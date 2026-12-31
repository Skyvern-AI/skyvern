from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.exc import IntegrityError

from skyvern.exceptions import InvalidCredentialId, SkyvernHTTPException
from skyvern.forge.failure_classifier import FAILURE_CLASSIFIER_V2_REASON_CODE
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.core.skyvern_context import SkyvernContext
from skyvern.forge.sdk.db.enums import WorkflowRunTriggerType
from skyvern.forge.sdk.schemas.har_evidence import (
    FINAL_HAR_USER_MATCH_REASON_CODE,
)
from skyvern.forge.sdk.schemas.workflow_runs import WorkflowRunBlock
from skyvern.forge.sdk.workflow.context_manager import WorkflowRunContext
from skyvern.forge.sdk.workflow.credential_fallback import (
    ANY_FAILURE,
    CREDENTIAL_FAILURES,
    _block_that_ended_the_run,
    _trigger_matches,
    maybe_start_credential_fallback_retry,
)
from skyvern.forge.sdk.workflow.models.parameter import CredentialParameter
from skyvern.forge.sdk.workflow.models.workflow import WorkflowRun, WorkflowRunStatus
from skyvern.forge.sdk.workflow.service import WorkflowService
from skyvern.forge.sdk.workflow.workflow_definition_converter import convert_workflow_definition
from skyvern.schemas.workflows import (
    BlockResult,
    BlockStatus,
    BlockType,
    CredentialParameterYAML,
    WorkflowDefinitionYAML,
)
from skyvern.webeye.browser_artifacts import BrowserArtifacts
from tests.unit.force_stub_app import make_workflow_run_attempts_fake


def _credential_parameter(
    *,
    key: str = "login_cred",
    credential_id: str = "cred_primary",
    credential_ids: list[str] | None = None,
    fallback_credential_ids: list[str] | None = None,
    fallback_trigger: str | None = None,
) -> CredentialParameter:
    now = datetime.now(timezone.utc)
    return CredentialParameter(
        key=key,
        credential_parameter_id=f"cp_{key}",
        workflow_id="wf_test",
        credential_id=credential_id,
        credential_ids=credential_ids,
        fallback_credential_ids=fallback_credential_ids,
        fallback_trigger=fallback_trigger,
        created_at=now,
        modified_at=now,
    )


def _workflow_run(
    *,
    workflow_run_id: str = "wr_failed",
    status: WorkflowRunStatus = WorkflowRunStatus.failed,
    failure_category: list[dict] | None = None,
    failure_reason: str | None = "login failed",
    fallback_attempt: int | None = None,
    parent_workflow_run_id: str | None = None,
    debug_session_id: str | None = None,
    retried_from_workflow_run_id: str | None = None,
    browser_session_id: str | None = None,
    browser_profile_id: str | None = None,
    browser_address: str | None = None,
    cdp_connect_headers: dict[str, str] | None = None,
    extra_http_headers: dict[str, str] | None = None,
    workflow_schedule_id: str | None = None,
    copilot_session_id: str | None = None,
    start_fresh_browser: bool | None = None,
    otp_request_id: str | None = None,
) -> WorkflowRun:
    now = datetime.now(timezone.utc)
    return WorkflowRun(
        workflow_run_id=workflow_run_id,
        workflow_id="wf_test",
        workflow_permanent_id="wpid_test",
        organization_id="org_test",
        status=status,
        failure_reason=failure_reason,
        failure_category=failure_category,
        fallback_attempt=fallback_attempt,
        parent_workflow_run_id=parent_workflow_run_id,
        debug_session_id=debug_session_id,
        retried_from_workflow_run_id=retried_from_workflow_run_id,
        browser_session_id=browser_session_id,
        browser_profile_id=browser_profile_id,
        browser_address=browser_address,
        cdp_connect_headers=cdp_connect_headers,
        extra_http_headers=extra_http_headers,
        workflow_schedule_id=workflow_schedule_id,
        copilot_session_id=copilot_session_id,
        start_fresh_browser=start_fresh_browser,
        otp_request_id=otp_request_id,
        trigger_type=WorkflowRunTriggerType.api,
        created_at=now,
        modified_at=now,
    )


def _workflow(parameters: list[CredentialParameter]) -> SimpleNamespace:
    return SimpleNamespace(
        workflow_id="wf_test",
        workflow_permanent_id="wpid_test",
        version=7,
        title="Workflow",
        workflow_definition=SimpleNamespace(parameters=parameters),
    )


async def _validate_parameter(parameter: CredentialParameter, existing_ids: list[str] | None = None) -> None:
    service = WorkflowService()
    organization = SimpleNamespace(organization_id="org_test")
    existing = [SimpleNamespace(credential_id=credential_id) for credential_id in existing_ids or []]
    with patch("skyvern.forge.sdk.workflow.service.app") as mock_app:
        mock_app.AGENT_FUNCTION.enforce_credential_use = AsyncMock()
        mock_app.DATABASE.credentials.get_credentials_by_ids = AsyncMock(return_value=existing)
        await service._validate_and_normalize_credential_rotation_parameters([parameter], organization)


@pytest.mark.asyncio
async def test_workflow_save_validation_dedupes_fallback_credentials_preserving_order() -> None:
    parameter = _credential_parameter(
        fallback_credential_ids=["cred_b", "cred_c", "cred_b", "cred_d", "cred_c"],
    )

    await _validate_parameter(parameter, ["cred_primary", "cred_b", "cred_c", "cred_d"])

    assert parameter.fallback_credential_ids == ["cred_b", "cred_c", "cred_d"]
    assert parameter.credential_id == "cred_primary"


@pytest.mark.asyncio
async def test_workflow_save_validation_rejects_unknown_fallback_credential_id() -> None:
    parameter = _credential_parameter(fallback_credential_ids=["cred_missing"])

    with pytest.raises(InvalidCredentialId):
        await _validate_parameter(parameter, ["cred_primary"])


@pytest.mark.asyncio
async def test_workflow_save_validation_rejects_bad_fallback_trigger() -> None:
    parameter = _credential_parameter(fallback_credential_ids=["cred_b"], fallback_trigger="later")

    with pytest.raises(SkyvernHTTPException, match="fallback_trigger"):
        await _validate_parameter(parameter, ["cred_primary", "cred_b"])


@pytest.mark.asyncio
async def test_workflow_save_validation_rejects_trigger_without_fallback_list() -> None:
    parameter = _credential_parameter(fallback_trigger=ANY_FAILURE)

    with pytest.raises(SkyvernHTTPException, match="requires fallback_credential_ids"):
        await _validate_parameter(parameter)


@pytest.mark.asyncio
async def test_workflow_save_validation_normalizes_empty_fallback_list_to_none() -> None:
    parameter = _credential_parameter(fallback_credential_ids=[])

    await _validate_parameter(parameter, ["cred_primary"])

    assert parameter.fallback_credential_ids is None


@pytest.mark.asyncio
async def test_workflow_save_validation_drops_primary_credential_from_fallbacks() -> None:
    parameter = _credential_parameter(fallback_credential_ids=["cred_primary", "cred_b"])

    await _validate_parameter(parameter, ["cred_primary", "cred_b"])

    assert parameter.fallback_credential_ids == ["cred_b"]


@pytest.mark.asyncio
async def test_workflow_save_validation_rejects_trigger_when_fallbacks_collapse_to_primary() -> None:
    parameter = _credential_parameter(fallback_credential_ids=["cred_primary"], fallback_trigger=ANY_FAILURE)

    with pytest.raises(SkyvernHTTPException, match="requires fallback_credential_ids"):
        await _validate_parameter(parameter)


@pytest.mark.asyncio
async def test_workflow_save_validation_rejects_rotation_with_fallback_credentials() -> None:
    parameter = _credential_parameter(
        credential_ids=["cred_primary", "cred_alt"],
        fallback_credential_ids=["cred_primary", "cred_b"],
    )

    with pytest.raises(SkyvernHTTPException) as exc_info:
        await _validate_parameter(parameter, ["cred_primary", "cred_alt", "cred_b"])

    assert exc_info.value.status_code == 400
    assert exc_info.value.message == (
        "credential parameter login_cred cannot combine credential_ids rotation with fallback_credential_ids; "
        "configure one or the other."
    )


@pytest.mark.asyncio
async def test_workflow_save_validation_allows_rotation_without_fallback_credentials() -> None:
    parameter = _credential_parameter(credential_ids=["cred_primary", "cred_alt"])

    await _validate_parameter(parameter, ["cred_primary", "cred_alt"])

    assert parameter.credential_ids == ["cred_primary", "cred_alt"]
    assert parameter.credential_id == "cred_primary"


@pytest.mark.asyncio
async def test_workflow_save_validation_allows_fallback_credentials_without_rotation() -> None:
    parameter = _credential_parameter(fallback_credential_ids=["cred_b", "cred_c"])

    await _validate_parameter(parameter, ["cred_primary", "cred_b", "cred_c"])

    assert parameter.credential_ids is None
    assert parameter.fallback_credential_ids == ["cred_b", "cred_c"]


@pytest.mark.parametrize("category", ["AUTH_FAILURE", "CREDENTIAL_ERROR"])
def test_credential_failure_trigger_matches_credential_categories(category: str) -> None:
    workflow_run = _workflow_run(failure_category=[{"category": category}])

    assert _trigger_matches(workflow_run, CREDENTIAL_FAILURES)


def test_credential_failure_trigger_ignores_noncredential_categories() -> None:
    workflow_run = _workflow_run(failure_category=[{"category": "ELEMENT_NOT_FOUND"}])

    assert not _trigger_matches(workflow_run, CREDENTIAL_FAILURES)


def test_credential_failure_trigger_falls_back_to_failure_reason_classification() -> None:
    workflow_run = _workflow_run(failure_category=None, failure_reason="The password was incorrect during login")

    assert _trigger_matches(workflow_run, CREDENTIAL_FAILURES)


@pytest.mark.parametrize("categories", [[], [{"category": "AUTH_FAILURE"}]])
def test_the_final_recording_match_claim_is_not_a_credential_category(categories: list) -> None:
    # A run holding only the claim still falls back to its failure reason, as a run without categories does.
    claim = {"reason_code": FINAL_HAR_USER_MATCH_REASON_CODE, "identity": {}, "state": "done"}
    workflow_run = _workflow_run(
        failure_category=[claim, *categories], failure_reason="The password was incorrect during login"
    )

    assert _trigger_matches(workflow_run, CREDENTIAL_FAILURES)


@pytest.mark.parametrize(
    ("model_label", "failure_reason", "matches"),
    [
        # The model's label alone never starts a fallback (ADR 0028)...
        ("AUTH_FAILURE", "Timed out waiting for the page", False),
        # ...and a list holding only the model's entry is reclassified from the failure reason, as an empty list is.
        ("ELEMENT_NOT_FOUND", "The password was incorrect during login", True),
    ],
)
def test_the_model_classifier_label_leaves_the_fallback_decision_unchanged(
    model_label: str, failure_reason: str, matches: bool
) -> None:
    model = {"category": model_label, "confidence_float": 0.9, "reason_code": FAILURE_CLASSIFIER_V2_REASON_CODE}
    workflow_run = _workflow_run(failure_category=[model], failure_reason=failure_reason)

    assert _trigger_matches(workflow_run, CREDENTIAL_FAILURES) is matches


@pytest.mark.parametrize(
    "status",
    [WorkflowRunStatus.failed, WorkflowRunStatus.terminated, WorkflowRunStatus.timed_out],
)
def test_any_failure_trigger_matches_failed_terminated_and_timed_out_runs(status: WorkflowRunStatus) -> None:
    workflow_run = _workflow_run(status=status, failure_category=[{"category": "ELEMENT_NOT_FOUND"}])

    assert _trigger_matches(workflow_run, ANY_FAILURE)


def test_credential_failures_trigger_ignores_timed_out_runs() -> None:
    workflow_run = _workflow_run(status=WorkflowRunStatus.timed_out, failure_category=[{"category": "AUTH_FAILURE"}])

    assert not _trigger_matches(workflow_run, CREDENTIAL_FAILURES)


PROXY_SESSION_MARKER_HEADER = "x-proxy-session-marker"


def _strip_marker_header(extra_http_headers: dict[str, str] | None) -> dict[str, str] | None:
    if not extra_http_headers:
        return extra_http_headers
    # Mirror the cloud strip contract: return the (possibly empty) mapping, never None, so
    # setup_workflow_run does not re-inherit the workflow's proxy headers.
    return {key: value for key, value in extra_http_headers.items() if key != PROXY_SESSION_MARKER_HEADER}


async def _run_fallback_retry(
    *,
    workflow_run: WorkflowRun,
    parameters: list[CredentialParameter],
    existing_retry_run_id: str | None = None,
    retried_by_results: list[str | None] | None = None,
    prior_selections: dict[str, str] | None = None,
    block_scoped: bool = False,
    missing_credential_ids: set[str] | None = None,
    run_workflow_error: Exception | None = None,
    flag_enabled: bool = True,
    flag_error: Exception | None = None,
    run_tags: dict[str, str] | None = None,
    run_group_item: object | None = None,
    block_error_codes: list[str] | None = None,
    block_rows: list[tuple[str, str | None, dict | None]] | None = None,
    child_runs: list[tuple[WorkflowRun, list[tuple[str, str | None, dict | None]]]] | None = None,
) -> tuple[str | None, AsyncMock, MagicMock]:
    captured: dict[str, object] = {}

    async def fake_run_workflow(**kwargs: object) -> WorkflowRun:
        captured["context_at_call"] = skyvern_context.current()
        if run_workflow_error is not None:
            raise run_workflow_error
        return _workflow_run(
            workflow_run_id="wr_retry",
            status=WorkflowRunStatus.created,
            failure_category=None,
            failure_reason=None,
            retried_from_workflow_run_id=kwargs["retried_from_workflow_run_id"],  # type: ignore[arg-type]
            fallback_attempt=kwargs["fallback_attempt"],  # type: ignore[arg-type]
        )

    run_workflow_mock = AsyncMock(side_effect=fake_run_workflow)
    run_workflow_mock.captured = captured
    with (
        patch("skyvern.forge.sdk.workflow.credential_fallback.app") as mock_app,
        patch("skyvern.services.workflow_service.run_workflow", run_workflow_mock),
    ):
        mock_app.EXPERIMENTATION_PROVIDER.is_feature_enabled_cached = AsyncMock(
            side_effect=flag_error, return_value=flag_enabled
        )
        mock_app.AGENT_FUNCTION.get_workflow_run_retry_refusal = AsyncMock(return_value=None)
        mock_app.AGENT_FUNCTION.is_block_scoped_workflow_run = AsyncMock(return_value=block_scoped)
        mock_app.AGENT_FUNCTION.strip_proxy_session_extra_http_headers = _strip_marker_header
        mock_app.DATABASE.debug.has_block_run_for_workflow_run = AsyncMock(return_value=False)

        def fake_rows(rows: list[tuple[str, str | None, dict | None]]) -> list[SimpleNamespace]:
            return [
                SimpleNamespace(
                    error_codes=block_error_codes or [],
                    status=status,
                    failure_reason=failure_reason,
                    output=output,
                    block_type=block_type[0]
                    if block_type
                    else BlockType.WORKFLOW_TRIGGER
                    if isinstance(output, dict) and "workflow_run_id" in output
                    else BlockType.CODE,
                )
                for status, failure_reason, output, *block_type in rows
            ]

        children = {run.workflow_run_id: (run, rows) for run, rows in child_runs or []}

        async def fake_get_workflow_run_blocks(workflow_run_id: str, organization_id: str) -> list[SimpleNamespace]:
            if workflow_run_id in children:
                return fake_rows(children[workflow_run_id][1])
            return fake_rows(block_rows or [("failed", None, None)])

        async def fake_get_workflow_run(workflow_run_id: str, organization_id: str) -> WorkflowRun | None:
            return children[workflow_run_id][0] if workflow_run_id in children else None

        mock_app.DATABASE.observer.get_workflow_run_blocks = AsyncMock(side_effect=fake_get_workflow_run_blocks)
        mock_app.DATABASE.workflow_runs.get_workflow_run = AsyncMock(side_effect=fake_get_workflow_run)
        mock_app.DATABASE.workflow_run_groups.get_item_by_workflow_run_id = AsyncMock(return_value=run_group_item)
        mock_app.WORKFLOW_SERVICE.get_workflow = AsyncMock(return_value=_workflow(parameters))
        if retried_by_results is not None:
            mock_app.DATABASE.workflow_runs.get_workflow_run_retried_by = AsyncMock(side_effect=retried_by_results)
        else:
            mock_app.DATABASE.workflow_runs.get_workflow_run_retried_by = AsyncMock(return_value=existing_retry_run_id)
        mock_app.DATABASE.workflow_run_credential_selections.get_selections_for_run = AsyncMock(
            return_value=prior_selections or {}
        )

        async def fake_get_credentials_by_ids(credential_ids: list[str], organization_id: str) -> list[SimpleNamespace]:
            return [
                SimpleNamespace(credential_id=credential_id)
                for credential_id in credential_ids
                if credential_id not in (missing_credential_ids or set())
            ]

        mock_app.DATABASE.credentials.get_credentials_by_ids = AsyncMock(side_effect=fake_get_credentials_by_ids)
        mock_app.DATABASE.workflow_runs.get_workflow_run_parameters = AsyncMock(
            return_value=[
                (
                    SimpleNamespace(key="account_id"),
                    SimpleNamespace(value="acct_1"),
                )
            ]
        )
        mock_app.DATABASE.organizations.get_organization = AsyncMock(
            return_value=SimpleNamespace(organization_id="org_test")
        )
        mock_app.DATABASE.tags.get_active_grouped_tags_for_run = AsyncMock(return_value=run_tags or {})
        result = await maybe_start_credential_fallback_retry(workflow_run, "org_test")
        return result, run_workflow_mock, mock_app


@pytest.mark.asyncio
async def test_any_failure_fallback_is_not_started_after_the_run_lost_its_browser() -> None:
    workflow_run = _workflow_run(failure_category=[{"category": "AUTH_FAILURE"}])
    login = _credential_parameter(fallback_credential_ids=["cred_fb1"], fallback_trigger=ANY_FAILURE)

    result, run_workflow_mock, _ = await _run_fallback_retry(
        workflow_run=workflow_run, parameters=[login], block_error_codes=["browser_connection_lost"]
    )

    assert result is None
    run_workflow_mock.assert_not_awaited()

    strict_run = _workflow_run(
        workflow_run_id="wr_strict",
        failure_category=[{"category": "AUTH_FAILURE"}],
        otp_request_id="otpr_strict",
    )
    strict_result, strict_run_workflow_mock, _ = await _run_fallback_retry(
        workflow_run=strict_run,
        parameters=[login],
    )

    assert strict_result is None
    assert "context_at_call" not in strict_run_workflow_mock.captured


_RENDER_TEXT = (
    "Failed to format CodeBlock parameters. Missing key or attribute in `login.password` (field code, line 3)."
)
_RENDER_ROW = ("failed", _RENDER_TEXT, {"failure_reason": _RENDER_TEXT, "render_failure": {"kind": "Missing key"}})
_LOGIN_ROW = ("failed", "Login rejected", {"failure_reason": "Login rejected"})
_CREDENTIAL_ROW = ("failed", "Credential not found", {"failure_reason": "Credential not found"})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("block_rows", "run_failure_reason", "fallback_starts"),
    [
        ([_RENDER_ROW], f"code block failed. failure reason: {_RENDER_TEXT}", False),
        ([("completed", None, None), _RENDER_ROW], f"code block failed. failure reason: {_RENDER_TEXT}", False),
        ([_LOGIN_ROW, _RENDER_ROW], "login block failed. failure reason: Login rejected", True),
        ([_LOGIN_ROW], "login block failed. failure reason: Login rejected", True),
        ([_RENDER_ROW, _LOGIN_ROW], "login block failed. failure reason: Login rejected", True),
        ([_CREDENTIAL_ROW, _RENDER_ROW], "code block failed. failure reason: Credential not found", True),
        ([_RENDER_ROW, ("completed", None, None)], f"code block failed. failure reason: {_RENDER_TEXT}", False),
        ([_RENDER_ROW], "Failed to initialize workflow run context: credential not found", True),
    ],
    ids=[
        "render-failure-ended-run",
        "finally-completed-after-it",
        "run-continued-past-it",
        "no-render-failure",
        "finally-failed-to-render-after-login-failure",
        "finally-failed-on-a-credential-after-a-continued-render-failure",
        "only-finally-failed-to-render",
        "earlier-attempt-render-failure-then-no-failed-row",
    ],
)
async def test_credential_failures_fallback_ignores_the_render_failure_that_ended_the_run(
    block_rows: list[tuple[str, str | None, dict | None]], run_failure_reason: str, fallback_starts: bool
) -> None:
    workflow_run = _workflow_run(failure_category=[{"category": "AUTH_FAILURE"}], failure_reason=run_failure_reason)
    login = _credential_parameter(fallback_credential_ids=["cred_fb1"])

    result, run_workflow_mock, _ = await _run_fallback_retry(
        workflow_run=workflow_run, parameters=[login], block_rows=block_rows
    )

    assert (result is not None) is fallback_starts
    assert run_workflow_mock.await_count == (1 if fallback_starts else 0)


_POWERBI_TEXT = "Power BI queries require every triggering workflow to be saved by the connection owner."
_POWERBI_OUTPUT = {
    "error": "trigger_chain_owner_required",
    "failure_category": [{"category": "CREDENTIAL_ERROR", "confidence_float": 1.0, "reasoning": _POWERBI_TEXT}],
}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ending_block_type", "transport", "fallback_starts"),
    [
        (BlockType.CODE, None, True),
        (BlockType.POWERBI_QUERY, None, False),
        (BlockType.SEND_EMAIL, "gmail", False),
        (BlockType.SEND_EMAIL, "outlook", False),
        (BlockType.SEND_EMAIL, "smtp", True),
    ],
    ids=["same-label-on-another-block", "powerbi-refusal", "gmail-send", "outlook-send", "smtp-send"],
)
async def test_credential_failures_fallback_ignores_a_powerbi_refusal_labeled_credential_error(
    ending_block_type: BlockType, transport: str | None, fallback_starts: bool
) -> None:
    workflow_run = _workflow_run(
        failure_category=_POWERBI_OUTPUT["failure_category"],
        failure_reason=f"powerbi block failed. failure reason: {_POWERBI_TEXT}",
    )
    login = _credential_parameter(fallback_credential_ids=["cred_fb1"])
    assert _trigger_matches(workflow_run, login.fallback_trigger) is True

    result, run_workflow_mock, _ = await _run_fallback_retry(
        workflow_run=workflow_run,
        parameters=[login],
        block_rows=[("failed", _POWERBI_TEXT, {**_POWERBI_OUTPUT, "transport": transport}, ending_block_type)],
    )

    assert (result is not None) is fallback_starts
    assert run_workflow_mock.await_count == (1 if fallback_starts else 0)


def _trigger_chain(
    depth: int, ending_rows: list[tuple[str, str | None, dict | None]], ending_reason: str
) -> tuple[
    list[tuple[str, str | None, dict | None]], str, list[tuple[WorkflowRun, list[tuple[str, str | None, dict | None]]]]
]:
    """A parent run whose workflow-trigger block runs a chain of `depth` child runs, the last ended by `ending_rows`."""
    child_runs = []
    rows, reason = ending_rows, ending_reason
    for level in range(depth, 0, -1):
        child_runs.append((_workflow_run(workflow_run_id=f"wr_child_{level}", failure_reason=reason), rows))
        rows = [("failed", reason, {"workflow_run_id": f"wr_child_{level}", "failure_reason": reason})]
        reason = f"workflow_trigger block failed. failure reason: {reason}"
    return rows, reason, child_runs


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("depth", "ending_rows", "ending_reason", "fallback_starts"),
    [
        (1, [_RENDER_ROW], f"code block failed. failure reason: {_RENDER_TEXT}", False),
        (1, [_LOGIN_ROW], "login block failed. failure reason: Login rejected", True),
        (10, [_RENDER_ROW], f"code block failed. failure reason: {_RENDER_TEXT}", False),
    ],
    ids=["child-ended-by-render-failure", "child-ended-by-login-failure", "deepest-supported-child"],
)
async def test_credential_failures_fallback_follows_a_workflow_trigger_into_its_child_run(
    depth: int,
    ending_rows: list[tuple[str, str | None, dict | None]],
    ending_reason: str,
    fallback_starts: bool,
) -> None:
    parent_rows, parent_reason, child_runs = _trigger_chain(depth, ending_rows, ending_reason)
    workflow_run = _workflow_run(failure_category=[{"category": "AUTH_FAILURE"}], failure_reason=parent_reason)
    login = _credential_parameter(fallback_credential_ids=["cred_fb1"])

    result, run_workflow_mock, _ = await _run_fallback_retry(
        workflow_run=workflow_run, parameters=[login], block_rows=parent_rows, child_runs=child_runs
    )

    assert (result is not None) is fallback_starts
    assert run_workflow_mock.await_count == (1 if fallback_starts else 0)


def _run_block(status: BlockStatus, failure_reason: str) -> WorkflowRunBlock:
    now = datetime.now(timezone.utc)
    return WorkflowRunBlock(
        workflow_run_block_id=f"wrb_{failure_reason}",
        workflow_run_id="wr_failed",
        organization_id="org_test",
        block_type=BlockType.CODE,
        status=status.value,
        failure_reason=failure_reason,
        created_at=now,
        modified_at=now,
    )


@pytest.mark.parametrize("status", [BlockStatus.failed, BlockStatus.terminated, BlockStatus.timed_out])
def test_the_ending_block_is_found_from_the_run_reason_the_service_writes(status: BlockStatus) -> None:
    block = SimpleNamespace(block_type=BlockType.CODE, continue_on_failure=False)
    block_result = BlockResult(success=False, output_parameter=MagicMock(), status=status, failure_reason=_RENDER_TEXT)
    _, run_failure_reason, _ = WorkflowService._resolve_block_terminal_outcome(
        block=block,  # type: ignore[arg-type]
        block_result=block_result,
    )
    ending = _run_block(status, _RENDER_TEXT)

    assert (
        _block_that_ended_the_run([ending, _run_block(BlockStatus.failed, "Login rejected")], run_failure_reason)
        is ending
    )


@pytest.mark.asyncio
async def test_fallback_attempt_one_uses_first_fallback_and_preserves_other_pins() -> None:
    workflow_run = _workflow_run(
        failure_category=[{"category": "AUTH_FAILURE"}],
        browser_session_id="pbs_live",
        browser_profile_id="bprof_old",
        workflow_schedule_id="ws_1",
    )
    login = _credential_parameter(fallback_credential_ids=["cred_fb1", "cred_fb2"])
    backup = _credential_parameter(
        key="backup_cred",
        credential_id="cred_backup_primary",
        credential_ids=["cred_backup_primary", "cred_backup_alt"],
    )

    result, run_workflow_mock, _ = await _run_fallback_retry(
        workflow_run=workflow_run,
        parameters=[login, backup],
        prior_selections={"backup_cred": "cred_backup_alt", "login_cred": "cred_primary"},
    )

    assert result == "wr_retry"
    kwargs = run_workflow_mock.await_args.kwargs
    assert kwargs["retried_from_workflow_run_id"] == "wr_failed"
    assert kwargs["fallback_attempt"] == 1
    assert kwargs["version"] == 7
    assert kwargs["trigger_type"] == WorkflowRunTriggerType.api
    assert kwargs["workflow_schedule_id"] == "ws_1"
    assert kwargs["workflow_request"].browser_session_id is None
    assert kwargs["workflow_request"].browser_profile_id is None
    assert kwargs["workflow_request"].data == {
        "account_id": "acct_1",
        "login_cred": "cred_fb1",
        "backup_cred": "cred_backup_alt",
    }


@pytest.mark.asyncio
async def test_fallback_attempt_two_advances_from_parameter_prior_selection() -> None:
    workflow_run = _workflow_run(failure_category=[{"category": "AUTH_FAILURE"}], fallback_attempt=1)
    login = _credential_parameter(fallback_credential_ids=["cred_fb1", "cred_fb2"])

    result, run_workflow_mock, _ = await _run_fallback_retry(
        workflow_run=workflow_run,
        parameters=[login],
        prior_selections={"login_cred": "cred_fb1"},
    )

    assert result == "wr_retry"
    assert run_workflow_mock.await_args.kwargs["fallback_attempt"] == 2
    assert run_workflow_mock.await_args.kwargs["workflow_request"].data["login_cred"] == "cred_fb2"


@pytest.mark.asyncio
async def test_mixed_triggers_advance_each_parameter_from_its_own_prior_selection() -> None:
    workflow_run = _workflow_run(failure_category=[{"category": "AUTH_FAILURE"}], fallback_attempt=1)
    any_failure_param = _credential_parameter(
        key="login_cred",
        fallback_credential_ids=["cred_a_fb1", "cred_a_fb2"],
        fallback_trigger=ANY_FAILURE,
    )
    credential_failure_param = _credential_parameter(
        key="backup_cred",
        credential_id="cred_backup_primary",
        fallback_credential_ids=["cred_b_fb1", "cred_b_fb2"],
        fallback_trigger=CREDENTIAL_FAILURES,
    )

    result, run_workflow_mock, _ = await _run_fallback_retry(
        workflow_run=workflow_run,
        parameters=[any_failure_param, credential_failure_param],
        prior_selections={"login_cred": "cred_a_fb1"},
    )

    assert result == "wr_retry"
    kwargs = run_workflow_mock.await_args.kwargs
    assert kwargs["fallback_attempt"] == 2
    assert kwargs["workflow_request"].data["login_cred"] == "cred_a_fb2"
    assert kwargs["workflow_request"].data["backup_cred"] == "cred_b_fb1"


@pytest.mark.asyncio
@pytest.mark.parametrize("is_group_item", [False, True])
async def test_a_run_group_child_never_starts_a_fallback_run(is_group_item: bool) -> None:
    workflow_run = _workflow_run(failure_category=[{"category": "AUTH_FAILURE"}], start_fresh_browser=True)

    result, run_workflow_mock, _ = await _run_fallback_retry(
        workflow_run=workflow_run,
        parameters=[_credential_parameter(fallback_credential_ids=["cred_fb1"])],
        run_group_item=SimpleNamespace(workflow_run_group_id="wrg_1") if is_group_item else None,
    )

    if is_group_item:
        assert result is None
        run_workflow_mock.assert_not_awaited()
    else:
        assert result == "wr_retry"


@pytest.mark.asyncio
async def test_fallback_exhaustion_creates_no_retry_run() -> None:
    workflow_run = _workflow_run(failure_category=[{"category": "AUTH_FAILURE"}], fallback_attempt=2)
    login = _credential_parameter(fallback_credential_ids=["cred_fb1", "cred_fb2"])

    result, run_workflow_mock, _ = await _run_fallback_retry(
        workflow_run=workflow_run,
        parameters=[login],
        prior_selections={"login_cred": "cred_fb2"},
    )

    assert result is None
    run_workflow_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_flag_disabled_creates_no_retry_run_and_reads_nothing() -> None:
    """Default-off gate: a run that would otherwise retry must do nothing at all.

    No retry run means no credits consumed and no webhook re-fired.
    """
    workflow_run = _workflow_run(failure_category=[{"category": "AUTH_FAILURE"}])
    login = _credential_parameter(fallback_credential_ids=["cred_fb1", "cred_fb2"])

    result, run_workflow_mock, mock_app = await _run_fallback_retry(
        workflow_run=workflow_run,
        parameters=[login],
        flag_enabled=False,
    )

    assert result is None
    run_workflow_mock.assert_not_awaited()
    mock_app.WORKFLOW_SERVICE.get_workflow.assert_not_called()
    mock_app.DATABASE.workflow_runs.get_workflow_run_retried_by.assert_not_called()


@pytest.mark.asyncio
async def test_flag_evaluation_failure_fails_closed() -> None:
    workflow_run = _workflow_run(failure_category=[{"category": "AUTH_FAILURE"}])
    login = _credential_parameter(fallback_credential_ids=["cred_fb1", "cred_fb2"])

    result, run_workflow_mock, _ = await _run_fallback_retry(
        workflow_run=workflow_run,
        parameters=[login],
        flag_error=RuntimeError("posthog is down"),
    )

    assert result is None
    run_workflow_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_deleted_fallback_credential_is_skipped_in_favor_of_next() -> None:
    workflow_run = _workflow_run(failure_category=[{"category": "AUTH_FAILURE"}])
    login = _credential_parameter(fallback_credential_ids=["cred_fb1", "cred_fb2"])

    result, run_workflow_mock, _ = await _run_fallback_retry(
        workflow_run=workflow_run,
        parameters=[login],
        missing_credential_ids={"cred_fb1"},
    )

    assert result == "wr_retry"
    kwargs = run_workflow_mock.await_args.kwargs
    assert kwargs["fallback_attempt"] == 1
    assert kwargs["workflow_request"].data["login_cred"] == "cred_fb2"


@pytest.mark.asyncio
async def test_all_fallback_credentials_deleted_does_not_advance() -> None:
    workflow_run = _workflow_run(failure_category=[{"category": "AUTH_FAILURE"}])
    login = _credential_parameter(fallback_credential_ids=["cred_fb1", "cred_fb2"])

    result, run_workflow_mock, _ = await _run_fallback_retry(
        workflow_run=workflow_run,
        parameters=[login],
        missing_credential_ids={"cred_fb1", "cred_fb2"},
    )

    assert result is None
    run_workflow_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_rotation_selected_prior_in_fallback_list_does_not_fake_progress() -> None:
    workflow_run = _workflow_run(failure_category=[{"category": "AUTH_FAILURE"}])
    login = _credential_parameter(
        credential_id="cred_a",
        credential_ids=["cred_a", "cred_b"],
        fallback_credential_ids=["cred_c", "cred_b"],
    )

    result, run_workflow_mock, _ = await _run_fallback_retry(
        workflow_run=workflow_run,
        parameters=[login],
        prior_selections={"login_cred": "cred_b"},
    )

    assert result == "wr_retry"
    kwargs = run_workflow_mock.await_args.kwargs
    assert kwargs["fallback_attempt"] == 1
    assert kwargs["workflow_request"].data["login_cred"] == "cred_c"


@pytest.mark.asyncio
async def test_retry_request_strips_credential_proxy_session_headers() -> None:
    workflow_run = _workflow_run(
        failure_category=[{"category": "AUTH_FAILURE"}],
        extra_http_headers={PROXY_SESSION_MARKER_HEADER: "proxy_sess_1", "x-custom": "keep"},
    )
    login = _credential_parameter(fallback_credential_ids=["cred_fb1"])

    result, run_workflow_mock, _ = await _run_fallback_retry(workflow_run=workflow_run, parameters=[login])

    assert result == "wr_retry"
    assert run_workflow_mock.await_args.kwargs["workflow_request"].extra_http_headers == {"x-custom": "keep"}


@pytest.mark.asyncio
async def test_retry_request_strips_headers_leaving_empty_mapping_not_none() -> None:
    # When the failed run's only header was the proxy-session marker, the strip must yield an empty
    # mapping (not None): setup_workflow_run treats None as "unset" and would re-inherit the
    # workflow's configured proxy header, defeating the strip.
    workflow_run = _workflow_run(
        failure_category=[{"category": "AUTH_FAILURE"}],
        extra_http_headers={PROXY_SESSION_MARKER_HEADER: "proxy_sess_1"},
    )
    login = _credential_parameter(fallback_credential_ids=["cred_fb1"])

    result, run_workflow_mock, _ = await _run_fallback_retry(workflow_run=workflow_run, parameters=[login])

    assert result == "wr_retry"
    assert run_workflow_mock.await_args.kwargs["workflow_request"].extra_http_headers == {}


@pytest.mark.asyncio
async def test_retry_clears_browser_address_and_cdp_headers() -> None:
    workflow_run = _workflow_run(
        failure_category=[{"category": "AUTH_FAILURE"}],
        browser_address="http://remote-cdp:9222",
        cdp_connect_headers={"authorization": "Bearer stale"},
    )
    login = _credential_parameter(fallback_credential_ids=["cred_fb1"])

    result, run_workflow_mock, _ = await _run_fallback_retry(workflow_run=workflow_run, parameters=[login])

    assert result == "wr_retry"
    request = run_workflow_mock.await_args.kwargs["workflow_request"]
    assert request.browser_address is None
    assert request.cdp_connect_headers is None


@pytest.mark.asyncio
async def test_retry_preserves_user_run_metadata() -> None:
    workflow_run = _workflow_run(failure_category=[{"category": "AUTH_FAILURE"}])
    login = _credential_parameter(fallback_credential_ids=["cred_fb1"])

    result, run_workflow_mock, _ = await _run_fallback_retry(
        workflow_run=workflow_run,
        parameters=[login],
        run_tags={"team": "growth", "env": "prod", "skyvern.event_inputs": "email"},
    )

    assert result == "wr_retry"
    sent = run_workflow_mock.await_args.kwargs
    assert sent["workflow_request"].run_metadata == {"team": "growth", "env": "prod"}
    assert sent["event_inputs"] == "email"


@pytest.mark.asyncio
async def test_completed_run_bails_before_flag_check_and_db_reads() -> None:
    # clean_up_workflow calls the hook for every run; a non-failure run must exit before touching
    # the flag provider or the database.
    workflow_run = _workflow_run(status=WorkflowRunStatus.completed, failure_category=None, failure_reason=None)
    login = _credential_parameter(fallback_credential_ids=["cred_fb1"])

    result, run_workflow_mock, mock_app = await _run_fallback_retry(workflow_run=workflow_run, parameters=[login])

    assert result is None
    run_workflow_mock.assert_not_awaited()
    mock_app.EXPERIMENTATION_PROVIDER.is_feature_enabled_cached.assert_not_awaited()
    mock_app.WORKFLOW_SERVICE.get_workflow.assert_not_awaited()


@pytest.mark.asyncio
async def test_ember_scoped_run_does_not_retry() -> None:
    workflow_run = _workflow_run(
        failure_category=[{"category": "AUTH_FAILURE"}],
        copilot_session_id="cs_1",
    )
    login = _credential_parameter(fallback_credential_ids=["cred_fb1"])

    result, run_workflow_mock, _ = await _run_fallback_retry(workflow_run=workflow_run, parameters=[login])

    assert result is None
    run_workflow_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_timed_out_run_with_any_failure_trigger_starts_retry() -> None:
    workflow_run = _workflow_run(status=WorkflowRunStatus.timed_out, failure_category=None)
    login = _credential_parameter(fallback_credential_ids=["cred_fb1"], fallback_trigger=ANY_FAILURE)

    result, run_workflow_mock, _ = await _run_fallback_retry(workflow_run=workflow_run, parameters=[login])

    assert result == "wr_retry"
    assert run_workflow_mock.await_args.kwargs["workflow_request"].data["login_cred"] == "cred_fb1"


@pytest.mark.asyncio
async def test_timed_out_run_with_credential_failures_trigger_does_not_retry() -> None:
    # A timeout is not a credential failure, so the default trigger must not advance the credential.
    workflow_run = _workflow_run(status=WorkflowRunStatus.timed_out, failure_category=None)
    login = _credential_parameter(fallback_credential_ids=["cred_fb1"], fallback_trigger=CREDENTIAL_FAILURES)

    result, run_workflow_mock, _ = await _run_fallback_retry(workflow_run=workflow_run, parameters=[login])

    assert result is None
    run_workflow_mock.assert_not_awaited()


@pytest.mark.asyncio
async def test_retry_run_creation_does_not_inherit_ambient_skyvern_context() -> None:
    workflow_run = _workflow_run(failure_category=[{"category": "AUTH_FAILURE"}])
    login = _credential_parameter(fallback_credential_ids=["cred_fb1"])
    ambient = SkyvernContext(run_id="wr_failed", workflow_run_id="wr_failed", root_workflow_run_id="wr_failed")
    skyvern_context.set(ambient)
    try:
        result, run_workflow_mock, _ = await _run_fallback_retry(workflow_run=workflow_run, parameters=[login])
        assert skyvern_context.current() is ambient
    finally:
        skyvern_context.reset()

    assert result == "wr_retry"
    context_at_call = run_workflow_mock.captured["context_at_call"]
    assert context_at_call is None or (context_at_call.run_id is None and context_at_call.root_workflow_run_id is None)


@pytest.mark.asyncio
async def test_duplicate_retry_integrity_error_recovers_existing_retry_run() -> None:
    workflow_run = _workflow_run(failure_category=[{"category": "AUTH_FAILURE"}])
    login = _credential_parameter(fallback_credential_ids=["cred_fb1"])
    duplicate_error = IntegrityError(
        "INSERT INTO workflow_runs",
        None,
        Exception('duplicate key value violates unique constraint "ix_workflow_runs_retried_from_workflow_run_id"'),
    )

    result, _, mock_app = await _run_fallback_retry(
        workflow_run=workflow_run,
        parameters=[login],
        retried_by_results=[None, "wr_existing"],
        run_workflow_error=duplicate_error,
    )

    assert result == "wr_existing"
    assert mock_app.DATABASE.workflow_runs.get_workflow_run_retried_by.await_count == 2


@pytest.mark.asyncio
async def test_unrelated_integrity_error_is_not_treated_as_duplicate_retry() -> None:
    workflow_run = _workflow_run(failure_category=[{"category": "AUTH_FAILURE"}])
    login = _credential_parameter(fallback_credential_ids=["cred_fb1"])
    unrelated_error = IntegrityError(
        "INSERT INTO workflow_runs",
        None,
        Exception('null value in column "organization_id" violates not-null constraint'),
    )

    result, _, mock_app = await _run_fallback_retry(
        workflow_run=workflow_run,
        parameters=[login],
        retried_by_results=[None, "wr_existing"],
        run_workflow_error=unrelated_error,
    )

    assert result is None
    assert mock_app.DATABASE.workflow_runs.get_workflow_run_retried_by.await_count == 1


@pytest.mark.asyncio
async def test_fallback_retry_idempotency_returns_existing_retry_run() -> None:
    workflow_run = _workflow_run(failure_category=[{"category": "AUTH_FAILURE"}])
    login = _credential_parameter(fallback_credential_ids=["cred_fb1"])

    result, run_workflow_mock, _ = await _run_fallback_retry(
        workflow_run=workflow_run,
        parameters=[login],
        existing_retry_run_id="wr_existing",
    )

    assert result == "wr_existing"
    run_workflow_mock.assert_not_awaited()


@pytest.mark.parametrize(
    ("workflow_run", "block_scoped"),
    [
        (_workflow_run(parent_workflow_run_id="wr_parent"), False),
        (_workflow_run(debug_session_id="debug_1"), False),
        (_workflow_run(), True),
    ],
)
@pytest.mark.asyncio
async def test_fallback_retry_guards_skip_nested_debug_and_block_scoped_runs(
    workflow_run: WorkflowRun,
    block_scoped: bool,
) -> None:
    login = _credential_parameter(fallback_credential_ids=["cred_fb1"])

    result, run_workflow_mock, _ = await _run_fallback_retry(
        workflow_run=workflow_run,
        parameters=[login],
        block_scoped=block_scoped,
    )

    assert result is None
    run_workflow_mock.assert_not_awaited()


def test_credential_override_accepts_fallback_pool_and_rejects_non_pool_id() -> None:
    service = WorkflowService()
    workflow = _workflow([_credential_parameter(fallback_credential_ids=["cred_fb1"])])

    overrides = service._get_run_credential_parameter_overrides(
        workflow=workflow,
        request_data={"login_cred": "cred_fb1"},
    )

    assert overrides == {"login_cred": "cred_fb1"}
    with pytest.raises(SkyvernHTTPException, match="configured rotation or fallback credentials"):
        service._get_run_credential_parameter_overrides(
            workflow=workflow,
            request_data={"login_cred": "cred_other"},
        )


@pytest.mark.asyncio
async def test_service_resolves_fallback_only_credential_parameter_from_pinned_selection() -> None:
    service = WorkflowService()
    parameter = _credential_parameter(fallback_credential_ids=["cred_fb1"])

    with patch("skyvern.forge.sdk.workflow.service.app") as mock_app:
        mock_app.WORKFLOW_CONTEXT_MANAGER.workflow_run_contexts = {}
        mock_app.DATABASE.workflow_run_credential_selections.get_selection = AsyncMock(return_value="cred_fb1")
        selected = await service._resolve_credential_parameter_id(
            parameter=parameter,
            workflow_run_id="wr_retry",
            organization_id="org_test",
            workflow_permanent_id="wpid_test",
        )

    assert selected == "cred_fb1"


@pytest.mark.asyncio
async def test_context_resolves_fallback_only_credential_parameter_from_pinned_selection_once() -> None:
    context = WorkflowRunContext(
        workflow_title="Workflow",
        workflow_id="wf_test",
        workflow_permanent_id="wpid_test",
        workflow_run_id="wr_retry",
        aws_client=MagicMock(),
    )
    parameter = _credential_parameter(fallback_credential_ids=["cred_fb1"])

    with patch("skyvern.forge.sdk.workflow.context_manager.app") as mock_app:
        get_selection = AsyncMock(return_value="cred_fb1")
        mock_app.DATABASE.workflow_run_credential_selections.get_selection = get_selection
        first = await context.resolve_credential_parameter_id(parameter, "org_test")
        second = await context.resolve_credential_parameter_id(parameter, "org_test")

    assert first == "cred_fb1"
    assert second == "cred_fb1"
    get_selection.assert_awaited_once_with(workflow_run_id="wr_retry", parameter_key="login_cred")


@pytest.mark.parametrize(
    ("pinned_selection", "expected"),
    [
        (None, "cred_runtime"),
        ("cred_fb1", "cred_fb1"),
    ],
)
@pytest.mark.asyncio
async def test_context_fallback_only_parameter_applies_credential_id_indirection(
    pinned_selection: str | None,
    expected: str,
) -> None:
    context = WorkflowRunContext(
        workflow_title="Workflow",
        workflow_id="wf_test",
        workflow_permanent_id="wpid_test",
        workflow_run_id="wr_retry",
        aws_client=MagicMock(),
    )
    context.parameters["credential_source"] = MagicMock()
    context.values["credential_source"] = "cred_runtime"
    parameter = _credential_parameter(
        credential_id="credential_source",
        fallback_credential_ids=["cred_fb1"],
    )

    with patch("skyvern.forge.sdk.workflow.context_manager.app") as mock_app:
        mock_app.DATABASE.workflow_run_credential_selections.get_selection = AsyncMock(return_value=pinned_selection)
        resolved = await context.resolve_credential_parameter_id(parameter, "org_test")

    assert resolved == expected


def test_yaml_to_credential_parameter_round_trip_preserves_fallback_fields() -> None:
    yaml_definition = WorkflowDefinitionYAML(
        parameters=[
            CredentialParameterYAML(
                key="login_cred",
                credential_id="cred_primary",
                fallback_credential_ids=["cred_fb1", "cred_fb2"],
                fallback_trigger=ANY_FAILURE,
            )
        ],
        blocks=[],
    )

    definition = convert_workflow_definition(yaml_definition, workflow_id="wf_test")
    parameter = definition.parameters[0]

    assert isinstance(parameter, CredentialParameter)
    assert parameter.fallback_credential_ids == ["cred_fb1", "cred_fb2"]
    assert parameter.fallback_trigger == ANY_FAILURE


@pytest.mark.asyncio
async def test_mark_workflow_run_as_failed_does_not_schedule_before_cleanup() -> None:
    # The retry must be scheduled from clean_up_workflow (after finally/cleanup), never from the
    # status marker — scheduling here would let the replacement run overlap the failed run's cleanup.
    service = WorkflowService()
    workflow_run = _workflow_run(failure_category=[{"category": "AUTH_FAILURE"}])
    service._update_workflow_run_status = AsyncMock(return_value=workflow_run)  # type: ignore[method-assign]
    service._schedule_credential_fallback_retry = MagicMock()  # type: ignore[method-assign]

    result = await service.mark_workflow_run_as_failed(
        workflow_run_id="wr_failed",
        failure_reason="login failed",
        failure_category=[{"category": "AUTH_FAILURE"}],
    )

    assert result == workflow_run
    service._schedule_credential_fallback_retry.assert_not_called()


@pytest.mark.asyncio
async def test_mark_workflow_run_as_terminated_does_not_schedule_before_cleanup() -> None:
    service = WorkflowService()
    workflow_run = _workflow_run(
        status=WorkflowRunStatus.terminated,
        failure_category=[{"category": "AUTH_FAILURE"}],
    )
    service._update_workflow_run_status = AsyncMock(return_value=workflow_run)  # type: ignore[method-assign]
    service._schedule_credential_fallback_retry = MagicMock()  # type: ignore[method-assign]

    result = await service.mark_workflow_run_as_terminated(
        workflow_run_id="wr_failed",
        failure_reason="login failed",
        failure_category=[{"category": "AUTH_FAILURE"}],
    )

    assert result == workflow_run
    service._schedule_credential_fallback_retry.assert_not_called()


@pytest.mark.asyncio
async def test_clean_up_workflow_schedules_credential_fallback_retry() -> None:
    service = WorkflowService()
    workflow_run = _workflow_run(failure_category=[{"category": "AUTH_FAILURE"}])
    workflow = _workflow([])
    service._schedule_credential_fallback_retry = MagicMock()  # type: ignore[method-assign]
    browser_cleanup_result = SimpleNamespace(
        browser_state=None,
        tasks=[],
        all_workflow_task_ids=[],
        child_workflow_run_ids=[],
        close_browser_on_completion=True,
        browser_session_write_back_attempted=True,
    )

    with (
        patch("skyvern.forge.sdk.workflow.service.app") as mock_app,
        patch("skyvern.forge.sdk.workflow.service.analytics") as mock_analytics,
    ):
        mock_analytics.capture = MagicMock()
        mock_app.ARTIFACT_MANAGER.wait_for_upload_aiotasks = AsyncMock()
        mock_app.STORAGE.save_downloaded_files = AsyncMock()
        mock_app.WORKFLOW_CONTEXT_MANAGER.has_workflow_run_context.return_value = False
        mock_app.WORKFLOW_CONTEXT_MANAGER.remove_workflow_run_context = MagicMock()
        mock_app.AGENT_FUNCTION.on_workflow_run_terminal = AsyncMock()
        mock_app.DATABASE.workflow_run_attempts = make_workflow_run_attempts_fake()

        await service.clean_up_workflow(
            workflow=workflow,
            workflow_run=workflow_run,
            need_call_webhook=False,
            browser_cleanup_result=browser_cleanup_result,  # type: ignore[arg-type]
        )

    service._schedule_credential_fallback_retry.assert_called_once_with(workflow_run)


@pytest.mark.asyncio
async def test_clean_up_workflow_preserves_body_success_without_retrying_finally_failure() -> None:
    service = WorkflowService()
    workflow_run = _workflow_run(failure_category=[{"category": "AUTH_FAILURE"}])
    workflow = _workflow([])
    service._schedule_credential_fallback_retry = MagicMock()  # type: ignore[method-assign]
    service.persist_video_data = AsyncMock()  # type: ignore[method-assign]
    persist_browser_session = AsyncMock()
    service._persist_workflow_browser_session_if_needed = persist_browser_session  # type: ignore[method-assign]
    browser_cleanup_result = SimpleNamespace(
        browser_state=SimpleNamespace(browser_artifacts=BrowserArtifacts()),
        tasks=[],
        all_workflow_task_ids=[],
        child_workflow_run_ids=[],
        close_browser_on_completion=True,
        browser_session_write_back_attempted=False,
    )

    with (
        patch("skyvern.forge.sdk.workflow.service.app") as mock_app,
        patch("skyvern.forge.sdk.workflow.service.analytics") as mock_analytics,
    ):
        mock_analytics.capture = MagicMock()
        mock_app.ARTIFACT_MANAGER.wait_for_upload_aiotasks = AsyncMock()
        mock_app.STORAGE.save_downloaded_files = AsyncMock()
        mock_app.WORKFLOW_CONTEXT_MANAGER.has_workflow_run_context.return_value = False
        mock_app.WORKFLOW_CONTEXT_MANAGER.remove_workflow_run_context = MagicMock()
        mock_app.AGENT_FUNCTION.on_workflow_run_terminal = AsyncMock()
        mock_app.DATABASE.workflow_run_attempts = make_workflow_run_attempts_fake()

        await service.clean_up_workflow(
            workflow=workflow,
            workflow_run=workflow_run,
            need_call_webhook=False,
            browser_cleanup_result=browser_cleanup_result,  # type: ignore[arg-type]
            browser_persistence_status=WorkflowRunStatus.completed,
            schedule_credential_fallback_retry=False,
        )

    persist_browser_session.assert_awaited_once()
    assert persist_browser_session.await_args is not None
    assert persist_browser_session.await_args.kwargs["workflow_run_status"] == WorkflowRunStatus.completed
    service._schedule_credential_fallback_retry.assert_not_called()


@pytest.mark.asyncio
async def test_clean_up_workflow_schedules_retry_even_when_webhook_raises() -> None:
    # The schedule lives in the finally block: a webhook-preparation failure must not swallow the
    # fallback retry (scheduling was removed from the status markers).
    service = WorkflowService()
    workflow_run = _workflow_run(failure_category=[{"category": "AUTH_FAILURE"}])
    workflow = _workflow([])
    service._schedule_credential_fallback_retry = MagicMock()  # type: ignore[method-assign]
    service.execute_workflow_webhook = AsyncMock(side_effect=RuntimeError("webhook prep failed"))  # type: ignore[method-assign]
    browser_cleanup_result = SimpleNamespace(
        browser_state=None,
        tasks=[],
        all_workflow_task_ids=[],
        child_workflow_run_ids=[],
        close_browser_on_completion=True,
        browser_session_write_back_attempted=True,
    )

    with (
        patch("skyvern.forge.sdk.workflow.service.app") as mock_app,
        patch("skyvern.forge.sdk.workflow.service.analytics") as mock_analytics,
    ):
        mock_analytics.capture = MagicMock()
        mock_app.ARTIFACT_MANAGER.wait_for_upload_aiotasks = AsyncMock()
        mock_app.STORAGE.save_downloaded_files = AsyncMock()
        mock_app.WORKFLOW_CONTEXT_MANAGER.has_workflow_run_context.return_value = False
        mock_app.WORKFLOW_CONTEXT_MANAGER.remove_workflow_run_context = MagicMock()
        mock_app.AGENT_FUNCTION.on_workflow_run_terminal = AsyncMock()
        mock_app.DATABASE.workflow_run_attempts = make_workflow_run_attempts_fake()

        with pytest.raises(RuntimeError):
            await service.clean_up_workflow(
                workflow=workflow,
                workflow_run=workflow_run,
                need_call_webhook=True,
                browser_cleanup_result=browser_cleanup_result,  # type: ignore[arg-type]
            )

    service._schedule_credential_fallback_retry.assert_called_once_with(workflow_run)


@pytest.mark.asyncio
async def test_clean_up_workflow_schedules_retry_when_earlier_cleanup_step_raises() -> None:
    # The schedule finally wraps the whole cleanup sequence, not just the webhook: a failure in an
    # earlier step (here wait_for_upload_aiotasks) must still schedule the eligible run's retry.
    service = WorkflowService()
    workflow_run = _workflow_run(failure_category=[{"category": "AUTH_FAILURE"}])
    workflow = _workflow([])
    service._schedule_credential_fallback_retry = MagicMock()  # type: ignore[method-assign]
    browser_cleanup_result = SimpleNamespace(
        browser_state=None,
        tasks=[],
        all_workflow_task_ids=["t_1"],
        child_workflow_run_ids=[],
        close_browser_on_completion=True,
        browser_session_write_back_attempted=True,
    )

    with (
        patch("skyvern.forge.sdk.workflow.service.app") as mock_app,
        patch("skyvern.forge.sdk.workflow.service.analytics") as mock_analytics,
    ):
        mock_analytics.capture = MagicMock()
        mock_app.ARTIFACT_MANAGER.wait_for_upload_aiotasks = AsyncMock(side_effect=RuntimeError("upload drain failed"))
        mock_app.STORAGE.save_downloaded_files = AsyncMock()
        mock_app.WORKFLOW_CONTEXT_MANAGER.has_workflow_run_context.return_value = False
        mock_app.WORKFLOW_CONTEXT_MANAGER.remove_workflow_run_context = MagicMock()
        mock_app.AGENT_FUNCTION.on_workflow_run_terminal = AsyncMock()
        mock_app.DATABASE.workflow_run_attempts = make_workflow_run_attempts_fake()

        with pytest.raises(RuntimeError):
            await service.clean_up_workflow(
                workflow=workflow,
                workflow_run=workflow_run,
                need_call_webhook=False,
                browser_cleanup_result=browser_cleanup_result,  # type: ignore[arg-type]
            )

    service._schedule_credential_fallback_retry.assert_called_once_with(workflow_run)


@pytest.mark.asyncio
async def test_fallback_hook_exception_does_not_raise() -> None:
    workflow_run = _workflow_run(failure_category=[{"category": "AUTH_FAILURE"}])

    with patch(
        "skyvern.forge.sdk.workflow.service.maybe_start_credential_fallback_retry",
        AsyncMock(side_effect=RuntimeError("boom")),
    ):
        await WorkflowService._start_credential_fallback_retry_best_effort(workflow_run)

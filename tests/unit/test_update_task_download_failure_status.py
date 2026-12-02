"""update_task enrichment: a terminal failure reason gains one bounded sentence when the run's latest
download-intent action received no file and passively observed a server 5xx.

The enrichment lives at the shared ForgeAgent.update_task persistence seam, so every terminal path --
fail_task, the max-steps terminate path, task_v3 -- inherits it. It is exception-agnostic and
page-agnostic: only the persisted download evidence folded across the run's steps decides, and only the
stored failure_reason changes -- never the classification.
"""

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from skyvern.errors.errors import ReachMaxRetriesError, TargetSiteError, UserDefinedError
from skyvern.exceptions import MissingElement
from skyvern.forge.agent import ForgeAgent
from skyvern.forge.sdk.db.agent_db import AgentDB
from skyvern.forge.sdk.db.repositories.tasks import TasksRepository
from skyvern.forge.sdk.models import StepStatus
from skyvern.forge.sdk.schemas.tasks import TaskOutput, TaskStatus
from skyvern.schemas.steps import AgentStepOutput
from skyvern.webeye.actions.actions import Action, ActionType, GotoUrlAction, TerminateAction
from skyvern.webeye.actions.models import DetailedAgentStepOutput
from skyvern.webeye.actions.responses import ActionFailure, ActionResult, ActionSuccess
from skyvern.webeye.navigation import StartUrlSiteError
from tests.unit.helpers import make_organization, make_step, make_task

_BLANK_PAGE_REASON = "Skyvern failed to load the website. The page may have become unresponsive during analysis."
_MAX_STEPS_REASON = "Skyvern reached the maximum number of steps allowed for this task."
_GENERIC_FAILED_REASON = "The task failed while attempting to retrieve the document."


def _download_intent_action() -> Action:
    return Action(action_type=ActionType.CLICK, element_id="download-link", download=True)


def _non_download_action() -> Action:
    return Action(action_type=ActionType.CLICK, element_id="menu")


def _failed_download_result(status: int) -> ActionSuccess:
    result = ActionSuccess()
    result.download_triggered = False
    result.download_failure_status = status
    return result


def _failed_download_result_without_status() -> ActionSuccess:
    result = ActionSuccess()
    result.download_triggered = False
    return result


def _successful_download_result() -> ActionSuccess:
    result = ActionSuccess()
    result.download_triggered = True
    result.downloaded_files = ["statement.pdf"]
    return result


def _saved_file_download_result_with_status(status: int) -> ActionSuccess:
    result = ActionSuccess()
    result.download_triggered = True
    result.downloaded_files = ["statement.pdf"]
    result.download_failure_status = status
    return result


def _triggered_empty_download_result(status: int) -> ActionSuccess:
    result = ActionSuccess()
    result.download_triggered = True
    result.download_failure_status = status
    return result


def _triggered_empty_download_result_without_status() -> ActionSuccess:
    result = ActionSuccess()
    result.download_triggered = True
    return result


def _ordinary_result() -> ActionSuccess:
    return ActionSuccess()


def _step_output(pairs: list[tuple[Action, list]]) -> AgentStepOutput:
    return AgentStepOutput(action_results=[], actions_and_results=pairs)


async def _run_update_task(
    *,
    step_specs: list[tuple[StepStatus, list[tuple[Action, list]] | None]],
    status: TaskStatus = TaskStatus.failed,
    reason: str | None = _GENERIC_FAILED_REASON,
    extracted_information: str | None = None,
    failure_category: list[dict] | None = None,
    get_task_steps_side_effect: Exception | None = None,
) -> tuple[AsyncMock, MagicMock]:
    now = datetime.now(UTC)
    org = make_organization(now)
    task = make_task(now, org, task_id="task-dl", workflow_run_id="wr-dl")
    updated = make_task(
        now,
        org,
        task_id="task-dl",
        workflow_run_id="wr-dl",
        status=status,
        failure_reason=reason,
        extracted_information=extracted_information,
    )

    steps = []
    for index, (step_status, pairs) in enumerate(step_specs):
        output = _step_output(pairs) if pairs is not None else None
        steps.append(make_step(now, task, step_id=f"step-{index}", status=step_status, order=index, output=output))

    agent = ForgeAgent()
    mock_app = MagicMock()
    mock_app.DATABASE.tasks.get_task = AsyncMock(return_value=task)
    if get_task_steps_side_effect is not None:
        mock_app.DATABASE.tasks.get_task_steps = AsyncMock(side_effect=get_task_steps_side_effect)
    else:
        mock_app.DATABASE.tasks.get_task_steps = AsyncMock(return_value=steps)
    claim = AsyncMock(return_value=(updated, False))
    mock_app.DATABASE.tasks.update_task_and_claim_finish = claim
    mock_app.DATABASE.tasks.get_workflow_run_block_engine_by_task_id = AsyncMock(return_value=None)
    mock_app.AGENT_FUNCTION.record_run_duration = AsyncMock()
    mock_app.AGENT_FUNCTION.on_task_completed = AsyncMock()

    with patch("skyvern.forge.agent.app", mock_app), patch("skyvern.forge.agent.save_task_logs", AsyncMock()):
        await agent.update_task(
            task,
            status=status,
            extracted_information=extracted_information,
            failure_reason=reason,
            failure_category=failure_category,
        )
    return claim, mock_app


def _stored_reason(claim: AsyncMock) -> str | None:
    return claim.await_args.kwargs.get("failure_reason")


_EXPECTED_500 = "An HTTP request made during the download action returned HTTP 500, and no file was received."


@pytest.mark.asyncio
async def test_blank_page_reason_with_5xx_is_still_enriched() -> None:
    claim, _ = await _run_update_task(
        step_specs=[(StepStatus.completed, [(_download_intent_action(), [_failed_download_result(500)])])],
        reason=_BLANK_PAGE_REASON,
    )
    assert _stored_reason(claim) == f"{_BLANK_PAGE_REASON} {_EXPECTED_500}"


@pytest.mark.asyncio
async def test_non_blank_failed_reason_with_latest_5xx_is_enriched() -> None:
    claim, _ = await _run_update_task(
        step_specs=[(StepStatus.completed, [(_download_intent_action(), [_failed_download_result(500)])])],
        status=TaskStatus.failed,
        reason=_GENERIC_FAILED_REASON,
    )
    assert _stored_reason(claim) == f"{_GENERIC_FAILED_REASON} {_EXPECTED_500}"


@pytest.mark.asyncio
async def test_terminated_after_ordinary_non_download_step_is_enriched() -> None:
    claim, _ = await _run_update_task(
        step_specs=[
            (StepStatus.completed, [(_download_intent_action(), [_failed_download_result(500)])]),
            (StepStatus.completed, [(_non_download_action(), [_ordinary_result()])]),
        ],
        status=TaskStatus.terminated,
        reason=_MAX_STEPS_REASON,
    )
    assert _stored_reason(claim) == f"{_MAX_STEPS_REASON} {_EXPECTED_500}"


@pytest.mark.asyncio
async def test_evidence_on_a_failed_step_is_enriched() -> None:
    claim, _ = await _run_update_task(
        step_specs=[(StepStatus.failed, [(_download_intent_action(), [_failed_download_result(500)])])],
        status=TaskStatus.failed,
    )
    assert _stored_reason(claim) == f"{_GENERIC_FAILED_REASON} {_EXPECTED_500}"


@pytest.mark.asyncio
@pytest.mark.parametrize("http_status", [500, 502, 503, 504])
async def test_status_sentence_uses_actual_status(http_status: int) -> None:
    claim, _ = await _run_update_task(
        step_specs=[(StepStatus.completed, [(_download_intent_action(), [_failed_download_result(http_status)])])],
    )
    assert f"HTTP {http_status}" in _stored_reason(claim)


@pytest.mark.asyncio
async def test_later_successful_download_clears_earlier_status() -> None:
    claim, _ = await _run_update_task(
        step_specs=[
            (StepStatus.completed, [(_download_intent_action(), [_failed_download_result(500)])]),
            (StepStatus.completed, [(_download_intent_action(), [_successful_download_result()])]),
        ],
    )
    assert _stored_reason(claim) == _GENERIC_FAILED_REASON


@pytest.mark.asyncio
async def test_saved_file_with_status_clears_status() -> None:
    # A saved file is ground truth: the latest download-intent action produced a non-empty
    # ``downloaded_files``, so its stamped status is ignored and the terminal reason is left unchanged.
    claim, _ = await _run_update_task(
        step_specs=[
            (StepStatus.completed, [(_download_intent_action(), [_saved_file_download_result_with_status(500)])])
        ],
    )
    assert _stored_reason(claim) == _GENERIC_FAILED_REASON


@pytest.mark.asyncio
async def test_triggered_but_empty_download_with_status_survives() -> None:
    # download_triggered=True is only a credited signal, not proof a file was saved. A credited-but-empty
    # action that carries a status keeps it, so the terminal reason is still enriched.
    claim, _ = await _run_update_task(
        step_specs=[(StepStatus.completed, [(_download_intent_action(), [_triggered_empty_download_result(500)])])],
    )
    assert _stored_reason(claim) == f"{_GENERIC_FAILED_REASON} {_EXPECTED_500}"


@pytest.mark.asyncio
async def test_later_triggered_but_empty_no_status_clears_earlier_status() -> None:
    # A later credited-but-empty action that observed no status is fresh evidence of no file, so it
    # clears the earlier stamped status even though download_triggered is True.
    claim, _ = await _run_update_task(
        step_specs=[
            (StepStatus.completed, [(_download_intent_action(), [_failed_download_result(500)])]),
            (StepStatus.completed, [(_download_intent_action(), [_triggered_empty_download_result_without_status()])]),
        ],
    )
    assert _stored_reason(claim) == _GENERIC_FAILED_REASON


@pytest.mark.asyncio
async def test_later_no_status_failed_download_clears_earlier_status() -> None:
    claim, _ = await _run_update_task(
        step_specs=[
            (StepStatus.completed, [(_download_intent_action(), [_failed_download_result(500)])]),
            (StepStatus.completed, [(_download_intent_action(), [_failed_download_result_without_status()])]),
        ],
    )
    assert _stored_reason(claim) == _GENERIC_FAILED_REASON


@pytest.mark.asyncio
async def test_ordinary_action_after_evidence_does_not_clear_it() -> None:
    claim, _ = await _run_update_task(
        step_specs=[
            (
                StepStatus.completed,
                [
                    (_download_intent_action(), [_failed_download_result(503)]),
                    (_non_download_action(), [_ordinary_result()]),
                ],
            ),
        ],
    )
    assert "HTTP 503" in _stored_reason(claim)


@pytest.mark.asyncio
async def test_successful_task_is_never_enriched() -> None:
    _, mock_app = await _run_update_task(
        step_specs=[(StepStatus.completed, [(_download_intent_action(), [_failed_download_result(500)])])],
        status=TaskStatus.completed,
        reason=None,
        extracted_information="the extracted quote",
    )
    mock_app.DATABASE.tasks.get_task_steps.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_steps_leaves_reason_unchanged() -> None:
    claim, _ = await _run_update_task(step_specs=[])
    assert _stored_reason(claim) == _GENERIC_FAILED_REASON


@pytest.mark.asyncio
async def test_no_download_evidence_leaves_reason_unchanged() -> None:
    claim, _ = await _run_update_task(
        step_specs=[(StepStatus.completed, [(_non_download_action(), [_ordinary_result()])])],
    )
    assert _stored_reason(claim) == _GENERIC_FAILED_REASON


@pytest.mark.asyncio
async def test_sentence_is_not_appended_twice() -> None:
    already = f"{_GENERIC_FAILED_REASON} {_EXPECTED_500}"
    claim, _ = await _run_update_task(
        step_specs=[(StepStatus.completed, [(_download_intent_action(), [_failed_download_result(500)])])],
        reason=already,
    )
    stored = _stored_reason(claim)
    assert stored == already
    assert stored.count("no file was received") == 1


@pytest.mark.asyncio
async def test_db_lookup_failure_leaves_reason_unchanged() -> None:
    claim, _ = await _run_update_task(
        step_specs=[(StepStatus.completed, [(_download_intent_action(), [_failed_download_result(500)])])],
        get_task_steps_side_effect=RuntimeError("db down"),
    )
    assert _stored_reason(claim) == _GENERIC_FAILED_REASON


@pytest.mark.asyncio
async def test_classification_is_passed_through_unchanged() -> None:
    category = [{"category": "download_failure", "reasoning": "example"}]
    claim, _ = await _run_update_task(
        step_specs=[(StepStatus.completed, [(_download_intent_action(), [_failed_download_result(500)])])],
        failure_category=category,
    )
    assert claim.await_args.kwargs.get("failure_category") == category


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("attributed", "later_attempt", "task_status", "site_error", "step_exception"),
    [
        (504, None, TaskStatus.failed, True, None),
        (504, None, TaskStatus.terminated, True, None),
        (504, "goto-revoked", TaskStatus.failed, False, None),
        (503, "goto-revoked", TaskStatus.failed, True, None),
        (504, "retry", TaskStatus.failed, False, None),
        (504, "saved", TaskStatus.failed, False, None),
        (None, None, TaskStatus.failed, False, None),
        (403, None, TaskStatus.failed, False, None),
        (504, None, TaskStatus.completed, False, None),
        (504, None, TaskStatus.canceled, False, None),
        ("start", None, TaskStatus.terminated, True, None),
        ("start-recovered", None, TaskStatus.terminated, False, None),
        ("start", "startup-current", TaskStatus.terminated, True, None),
        ("start", "startup-recovered", TaskStatus.terminated, False, None),
        ("start-action", "startup-recovered", TaskStatus.terminated, True, None),
        ("start", "retry", TaskStatus.failed, False, None),
        ("start-scrape", None, TaskStatus.failed, True, "ScrapingFailed"),
        ("start-refused", None, TaskStatus.failed, True, None),
        ("start", "refused", TaskStatus.failed, True, None),
        ("start-browser-lost", None, TaskStatus.failed, False, "MissingBrowserStatePage"),
        ("start-parse", None, TaskStatus.failed, False, "FailedToParseActionInstruction"),
        ("start-unsupported", None, TaskStatus.failed, False, "UnsupportedActionType"),
        ("start-unknown-enum", None, TaskStatus.failed, False, "KeyError"),
        ("start-planner", None, TaskStatus.failed, True, "UnsupportedActionType"),
        ("start", "instruction", TaskStatus.failed, False, None),
    ],
)
async def test_status_evidence_survives_step_output_serialization(
    sqlite_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    attributed: int | str | None,
    later_attempt: str | None,
    task_status: TaskStatus,
    site_error: bool,
    step_exception: str | None,
) -> None:
    database = AgentDB("sqlite+aiosqlite://", db_engine=sqlite_engine)
    org_id = "o_synthetic_download"
    organization = await database.organizations.create_organization("synthetic", organization_id=org_id)
    organization.max_retries_per_step = 1
    existing = [ReachMaxRetriesError().model_dump()] if task_status is TaskStatus.failed else []
    if task_status is TaskStatus.terminated:
        existing = [
            UserDefinedError(error_code=code, reasoning="Configured condition", confidence_float=1).model_dump()
            for code in ("WEBSITE_DOWN", "TARGET_SITE_ERROR")
        ]
    task = await database.tasks.create_task("https://example.com", None, None, None, None, organization_id=org_id)
    task_id = task.task_id
    task = await database.tasks.update_task(task_id, status=task_status, organization_id=org_id, errors=existing)
    finished_at = task.finished_at
    assert finished_at is not None

    revoked_goto = (attributed, later_attempt) == (504, "goto-revoked")
    action = GotoUrlAction(url=task.url) if revoked_goto else _download_intent_action()
    result = _failed_download_result(504)
    if isinstance(attributed, int) or attributed == "start-action":
        result.mark_target_site_failure(attributed if isinstance(attributed, int) else 503)
    refused = ActionFailure(MissingElement(element_id="missing"))
    retry_outputs = {
        "saved": _step_output([(action, [_successful_download_result()])]),
        "retry": _step_output([(action, [_failed_download_result_without_status()])]),
        "refused": _step_output([(action, [refused])]),
        "instruction": AgentStepOutput(step_exception="RuntimeError", instruction_failure=True),
        "goto-revoked": AgentStepOutput(target_site_failure_status=None),
    }
    outputs = [_step_output([(action, [result])])]
    if isinstance(attributed, str):
        document_is_current = attributed != "start-recovered"
        startup_actions: dict[str, list[tuple[Action, list[ActionResult]]]] = {
            "start": [(TerminateAction(reasoning="The opening page could not be used."), [ActionSuccess()])],
            "start-action": [(action, [result])],
            "start-refused": [(action, [refused])],
        }
        detailed = DetailedAgentStepOutput(
            scraped_page=None,
            extract_action_prompt=None,
            llm_response=None,
            actions=None,
            action_results=None,
            actions_and_results=startup_actions.get(attributed.removesuffix("-recovered"), []),
            step_exception=step_exception,
            instruction_failure=attributed in ("start-unsupported", "start-unknown-enum"),
            start_url_site_error=StartUrlSiteError(504, AsyncMock(), lambda: document_is_current),
        )
        outputs[0] = detailed.to_agent_step_output()
        if later_attempt in ("startup-current", "startup-recovered"):
            document_is_current = later_attempt == "startup-current"
            detailed.actions_and_results = []
            retry_outputs[later_attempt] = detailed.to_agent_step_output()
    if later_attempt:
        outputs.append(retry_outputs[later_attempt])
    agent = ForgeAgent()
    monkeypatch.setattr("skyvern.forge.agent.app", SimpleNamespace(DATABASE=database))
    step = await database.tasks.create_step(task_id, order=0, retry_index=0, organization_id=org_id)
    for index, output in enumerate(outputs):
        step = await database.tasks.update_step(
            task_id, step.step_id, status=StepStatus.failed, output=output, organization_id=org_id
        )
        if index + 1 < len(outputs):
            retry = await agent.handle_failed_step(organization, task, step)
            assert retry is not None and retry.retry_index == step.retry_index + 1
            step = retry

    steps = await database.tasks.get_task_steps(task_id, org_id)
    assert steps[0].output is not None
    if attributed == "start-action":
        assert steps[0].output.observed_target_site_failure() == 503
    elif isinstance(attributed, str):
        expected = None if attributed == "start-recovered" or steps[0].output.blocks_target_site_error() else 504
        assert steps[0].output.start_url_site_failure_status == expected
    else:
        assert steps[0].output.actions_and_results[0][1][0].download_failure_status == 504
    later_summary = "A later failure summary for this execution."
    if site_error:
        await database.tasks.update_task(task_id, organization_id=org_id, failure_reason=later_summary)
    first = await agent._record_target_site_error(task)
    repeat = await agent._record_target_site_error(task)
    stored = await database.tasks.get_task(task_id, org_id)
    assert stored is not None and stored.status is task_status
    assert [row["error_code"] for row in stored.errors] == [
        *(row["error_code"] for row in existing),
        *(["TARGET_SITE_ERROR"] if site_error else []),
    ]
    assert stored.to_task_response().errors == TaskOutput.from_task(stored).errors == stored.errors
    assert first.errors == repeat.errors == stored.errors
    assert first.failure_reason == repeat.failure_reason == stored.failure_reason
    if site_error:
        assert stored.errors[-1]["error_type"] == "SYSTEM_DEFINED_ERROR"
        fact = "HTTP 503" if attributed in ("start-action", 503) else "HTTP 504"
        assert fact in stored.errors[-1]["reasoning"]
        assert stored.failure_reason and stored.failure_reason.count(fact) == 1
        assert stored.failure_reason.startswith(later_summary)
        reset = await database.tasks.reset_task_for_rerun(task_id, org_id)
        assert reset.errors == existing and reset.finished_at is None
        next_error = TargetSiteError(reasoning="HTTP 503").model_dump()

        async def annotate(repository: TasksRepository, finish: datetime):
            return await repository.set_final_failure_diagnostic(
                task_id, org_id, finish, system_errors=[next_error], compose_failure_reason=lambda _reason: "HTTP 503"
            )

        assert await annotate(database.tasks, finished_at) is None
        assert reset.errors == (await database.tasks.get_task(task_id, org_id)).errors
        restarted = await database.tasks.update_task(task_id, organization_id=org_id, status=TaskStatus.failed)
        next_finish = restarted.finished_at
        assert next_finish is not None and next_finish != finished_at

        class ResetAfterCommit(AsyncSession):
            async def commit(self) -> None:
                await super().commit()
                await database.tasks.reset_task_for_rerun(task_id, org_id)

        writer = TasksRepository(async_sessionmaker(sqlite_engine, class_=ResetAfterCommit, expire_on_commit=False))
        rerun = await annotate(writer, next_finish)
        assert rerun is not None and rerun.errors == [*existing, next_error]
        assert rerun.status is TaskStatus.failed and rerun.finished_at == next_finish
        current = await database.tasks.get_task(task_id, org_id)
        assert current is not None and current.status is TaskStatus.created and current.errors == existing

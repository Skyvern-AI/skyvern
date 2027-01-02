import asyncio
from collections.abc import Awaitable, Callable, Coroutine, Hashable
from contextlib import suppress
from datetime import datetime, timedelta
from time import monotonic_ns
from typing import Any, TypeVar, TypeVarTuple

import structlog
from fastapi import HTTPException, status
from opentelemetry import trace

from skyvern.config import settings
from skyvern.exceptions import OrganizationNotFound, TaskNotFound, WorkflowRunNotFound
from skyvern.forge import app
from skyvern.forge.request_logging import mark_request_load_shed
from skyvern.forge.sdk.db.datetime_utils import naive_utc_now, to_naive_utc
from skyvern.forge.sdk.executor.factory import AsyncExecutorFactory
from skyvern.forge.sdk.services.browser_session_artifacts import (
    REDACTED_ARTIFACT,
    REDACTED_URL,
    browser_session_artifact_read_scope,
)
from skyvern.forge.sdk.services.request_principal import RequestPrincipal
from skyvern.forge.sdk.services.request_reads import (
    RunStatusLinks,
    capture_run_status_links,
    defer_file_link_issuance,
    request_reads,
    run_status_link_capture,
)
from skyvern.forge.sdk.workflow.large_outputs import (
    LargeOutputs,
    LargeOutputsBusy,
    LargeOutputsFound,
    LargeOutputsNotSplit,
    large_outputs_place,
)
from skyvern.forge.sdk.workflow.models.workflow import WorkflowRun, WorkflowRunStatus, WorkflowRunWithWorkflowResponse
from skyvern.forge.sdk.workflow.response_value_caps import (
    truncate_oversized_response_text,
    truncate_oversized_response_value,
)
from skyvern.forge.sdk.workflow.retry_policy import (
    LEASE_TAKEOVER_SECONDS,
    RetryDecision,
    get_recorded_decision,
    is_retry_pending,
)
from skyvern.schemas.runs import (
    BulkCancelRunsResponse,
    RunEngine,
    RunResponse,
    RunType,
    TaskRunRequest,
    TaskRunResponse,
)
from skyvern.schemas.webhooks import RunWebhookReplayResponse
from skyvern.services import (
    task_v1_service,
    task_v2_service,
    uploaded_file_service,
    webhook_service,
    workflow_service,
)

LOG = structlog.get_logger()

# A cancel of a run live longer than this sends its final webhook at once rather than leaving it to the run's finalizer.
CANCEL_SENDS_FINAL_WEBHOOK_AFTER_RUNNING = timedelta(hours=4)

T = TypeVar("T")
Ts = TypeVarTuple("Ts")

_IN_FLIGHT: dict[tuple[Hashable, ...], asyncio.Task[Any]] = {}


async def build_workflow_and_run_from_workflow_run_id(
    organization_id: str, workflow_run_id: str, cap_output_values: bool
) -> WorkflowRunWithWorkflowResponse:
    async with app.DATABASE.Session.reading():
        workflow = await app.WORKFLOW_SERVICE.get_workflow_by_workflow_run_id(
            workflow_run_id=workflow_run_id,
            organization_id=organization_id,
            filter_deleted=False,
        )

        workflow_run_status_response = await app.WORKFLOW_SERVICE.build_workflow_run_status_response(
            workflow_permanent_id=workflow.workflow_permanent_id,
            workflow_run_id=workflow_run_id,
            organization_id=organization_id,
            include_cost=True,
            allow_deleted=True,
            cap_output_values=cap_output_values,
        )
        marked_input_above = await app.DATABASE.workflow_runs.has_marked_input_above(workflow_run_id, organization_id)

    browser_session = await app.DATABASE.browser_sessions.get_persistent_browser_session_by_runnable_id(
        runnable_id=workflow_run_id,
        organization_id=organization_id,
    )
    workflow_run_status_api_response = workflow_run_status_response.model_dump(by_alias=True)
    browser_session_id = browser_session.persistent_browser_session_id if browser_session else None
    workflow_run_status_api_response["browser_session_id"] = browser_session_id or workflow_run_status_api_response.get(
        "browser_session_id"
    )

    workflow_run_status_api_response["workflow"] = workflow
    workflow_run_status_api_response["marked_input_above"] = marked_input_above

    if settings.WORKFLOW_INTEGRATION_UPDATES_ENABLED:
        workflow_run_status_api_response["started_by"] = await app.AGENT_FUNCTION.workflow_run_started_by(
            organization_id, workflow_run_id
        )

    response = WorkflowRunWithWorkflowResponse.model_validate(workflow_run_status_api_response)

    return response


async def coalesce_in_flight(build: Callable[[*Ts], Coroutine[Any, Any, T]], *args: *Ts) -> T:
    """Overlapping calls of one build with equal arguments await a single run of it, and a finished result is never
    reused. A caller that joins an in-flight build can get a result older than its own request."""
    caller = run_status_link_capture.get()
    splits_large_outputs = caller is not None and caller.splits_large_outputs
    # A signed response must never be shared across callers with different artifact permissions.
    key = (build, browser_session_artifact_read_scope(), splits_large_outputs, *args)
    task = _IN_FLIGHT.get(key)
    if task is None or task.done():

        async def build_with_status_links() -> tuple[T, RunStatusLinks | None, LargeOutputs | None]:
            # create_task copies the creator's context. Only the individual waiters own collectors.
            token = request_reads.set(None)
            try:
                with capture_run_status_links(splits_large_outputs) as capture, defer_file_link_issuance():
                    try:
                        result = await build(*args)
                        return result, capture.links, None
                    except LargeOutputsFound as exc:
                        organization_id = exc.organization_id

                    async def rebuild(large_outputs: LargeOutputs) -> tuple[T, RunStatusLinks | None, LargeOutputs]:
                        app.AGENT_FUNCTION.forget_authorization_decisions()
                        capture.links, capture.large_outputs = None, large_outputs
                        try:
                            return await build(*args), capture.links, large_outputs
                        except BaseException:
                            # The exception can keep this object until a full garbage collection.
                            large_outputs.close()
                            raise

                    async with large_outputs_place(organization_id) as large_outputs:
                        try:
                            with suppress(LargeOutputsNotSplit):
                                return await rebuild(large_outputs)
                            await large_outputs.reserve_large_memory()
                            return await rebuild(LargeOutputs(in_process=True))
                        finally:
                            capture.large_outputs = None
            finally:
                request_reads.reset(token)

        task = asyncio.create_task(build_with_status_links())
        _IN_FLIGHT[key] = task

        def _forget(done: asyncio.Task[tuple[T, RunStatusLinks | None, LargeOutputs | None]]) -> None:
            if _IN_FLIGHT.get(key) is done:
                del _IN_FLIGHT[key]
            if not done.cancelled():
                # Marks the exception retrieved so asyncio does not log it when every waiter cancelled.
                done.exception()

        task.add_done_callback(_forget)
    # Shielded so one poller disconnecting does not cancel the build the other pollers are waiting on.
    try:
        result, links, large_outputs = await asyncio.shield(task)
    except LargeOutputsBusy:
        mark_request_load_shed()
        raise
    finally:
        # A failed task keeps its exception, and the exception keeps this frame.
        del task
    if caller is not None:
        caller.links = links
        caller.large_outputs = large_outputs
        if large_outputs is not None:
            app.AGENT_FUNCTION.forget_authorization_decisions()
    return result


async def _build_sdk_run_response(
    run_id: str, organization_id: str, cap_output_values: bool
) -> tuple[RunResponse | None, int, trace.SpanContext]:
    # Unified GET omits the console log and task final screenshot URL. Workflow-backed screenshots are built separately.
    creator = trace.get_current_span().get_span_context()
    started = monotonic_ns()
    response = await get_run_response(run_id, organization_id, cap_output_values, False, False)
    return response, monotonic_ns() - started, creator


async def get_run_response_coalesced(run_id: str, organization_id: str, cap_output_values: bool) -> RunResponse | None:
    response, build_wall_ns, creator = await coalesce_in_flight(
        _build_sdk_run_response, run_id, organization_id, cap_output_values
    )
    span = trace.get_current_span()
    if response is not None and span.is_recording():
        span.set_attribute("skyvern.sdk_run.build_wall_ms", build_wall_ns / 1_000_000)
        if creator.is_valid:
            reused = creator != span.get_span_context()
            span.set_attribute("skyvern.sdk_run.build_reused", reused)
            if reused:
                span.add_link(creator)
    return response


async def get_run_response(
    run_id: str,
    organization_id: str | None = None,
    cap_output_values: bool = False,
    need_browser_log: bool = True,
    need_final_screenshot: bool = True,
) -> RunResponse | None:
    # Task responses are built outside this scope because they read storage between queries, which would hold its
    # connection; the workflow status build hands the connection back before its own storage reads.
    async with app.DATABASE.Session.reading():
        run = await app.DATABASE.tasks.get_run(run_id, organization_id=organization_id)
        if not run:
            # try to see if it's a workflow run id for task v2
            task_v2 = await app.DATABASE.observer.get_task_v2_by_workflow_run_id(
                run_id, organization_id=organization_id
            )
            if task_v2:
                run = await app.DATABASE.tasks.get_run(task_v2.observer_cruise_id, organization_id=organization_id)
        if run and run.task_run_type == RunType.workflow_run:
            return await workflow_service.get_workflow_run_response(
                run.run_id, organization_id=organization_id, cap_output_values=cap_output_values
            )

    if not run:
        return None

    if (
        run.task_run_type == RunType.task_v1
        or run.task_run_type == RunType.openai_cua
        or run.task_run_type == RunType.anthropic_cua
        or run.task_run_type == RunType.ui_tars
        or run.task_run_type == RunType.task_v3
    ):
        # fetch task v1 from db and transform to task run response
        try:
            task_v1_response = await task_v1_service.get_task_v1_response(
                task_id=run.run_id,
                organization_id=organization_id,
                need_browser_log=need_browser_log,
                need_final_screenshot=need_final_screenshot,
            )
        except TaskNotFound:
            return None
        run_engine = RunEngine.skyvern_v1
        if run.task_run_type == RunType.openai_cua:
            run_engine = RunEngine.openai_cua
        elif run.task_run_type == RunType.anthropic_cua:
            run_engine = RunEngine.anthropic_cua
        elif run.task_run_type == RunType.ui_tars:
            run_engine = RunEngine.ui_tars
        elif run.task_run_type == RunType.task_v3:
            run_engine = RunEngine.skyvern_v3

        return TaskRunResponse(
            run_id=run.run_id,
            run_type=run.task_run_type,
            status=str(task_v1_response.status),
            output=(
                truncate_oversized_response_value(task_v1_response.extracted_information, run_id=run.run_id)
                if cap_output_values
                else task_v1_response.extracted_information
            ),
            failure_reason=(
                truncate_oversized_response_text(task_v1_response.failure_reason)
                if cap_output_values
                else task_v1_response.failure_reason
            ),
            queued_at=task_v1_response.queued_at,
            started_at=task_v1_response.started_at,
            finished_at=task_v1_response.finished_at,
            created_at=task_v1_response.created_at,
            modified_at=task_v1_response.modified_at,
            app_url=f"{settings.SKYVERN_APP_URL.rstrip('/')}/tasks/{task_v1_response.task_id}",
            browser_session_id=task_v1_response.browser_session_id,
            max_screenshot_scrolls=task_v1_response.max_screenshot_scrolls,
            recording_url=task_v1_response.recording_url,
            recording_archived=task_v1_response.recording_archived,
            screenshot_urls=task_v1_response.action_screenshot_urls,
            downloaded_files=task_v1_response.downloaded_files,
            run_request=TaskRunRequest(
                engine=run_engine,
                otp_request_id=task_v1_response.request.otp_request_id,
                # An extraction-only task has no navigation goal, so resolve the prompt the same
                # way the agent resolves its first-turn goal instead of failing validation.
                prompt=task_v1_response.request.navigation_goal or task_v1_response.request.data_extraction_goal or "",
                url=None
                if task_v1_response.request.url in {REDACTED_ARTIFACT, REDACTED_URL}
                else task_v1_response.request.url,
                webhook_url=task_v1_response.request.webhook_callback_url,
                totp_identifier=task_v1_response.request.totp_identifier,
                totp_url=task_v1_response.request.totp_verification_url,
                proxy_location=task_v1_response.request.proxy_location,
                max_steps=task_v1_response.max_steps_per_run,
                data_extraction_schema=task_v1_response.request.extracted_information_schema,
                error_code_mapping=task_v1_response.request.error_code_mapping,
                max_screenshot_scrolls=task_v1_response.request.max_screenshot_scrolls,
            ),
            errors=task_v1_response.errors,
            step_count=task_v1_response.step_count,
        )
    elif run.task_run_type == RunType.task_v2:
        task_v2 = await app.DATABASE.observer.get_task_v2(run.run_id, organization_id=organization_id)
        if not task_v2:
            return None
        return await task_v2_service.build_task_v2_run_response(task_v2, cap_output_values=cap_output_values)
    raise ValueError(f"Invalid task run type: {run.task_run_type}")


async def cancel_task_v1(
    task_id: str,
    organization_id: str | None = None,
    api_key: str | None = None,
    on_transition: Callable[[], Awaitable[None]] | None = None,
    audit_actor: RequestPrincipal | None = None,
) -> bool:
    task = await app.DATABASE.tasks.get_task(task_id, organization_id=organization_id)
    if not task:
        raise TaskNotFound(task_id=task_id)
    task, transitioned = await app.agent.update_task_for_cancel(
        task, audit_actor=audit_actor, on_transition=on_transition
    )
    # A cancel short-circuits the run's own teardown, so the attachments are deleted here
    # instead. Same ordering as teardown: bytes gone before the webhook announces the run.
    await uploaded_file_service.delete_files_attached_to_run(run_id=task_id)
    await app.agent.execute_task_webhook(task=task, api_key=api_key)
    return transitioned


async def cancel_task_v2(
    task_id: str,
    organization_id: str | None = None,
    on_transition: Callable[[], Awaitable[None]] | None = None,
    audit_actor: RequestPrincipal | None = None,
) -> bool:
    task_v2 = await app.DATABASE.observer.get_task_v2(task_id, organization_id=organization_id)
    if not task_v2:
        raise TaskNotFound(task_id=task_id)

    transitioned = False

    async def _on_transition() -> None:
        nonlocal transitioned
        transitioned = True
        if on_transition is not None:
            await on_transition()

    await task_v2_service.mark_task_v2_as_canceled(
        task_v2_id=task_id,
        workflow_run_id=task_v2.workflow_run_id,
        organization_id=organization_id,
        on_transition=_on_transition,
        audit_actor=audit_actor,
        requested_externally=True,
    )
    # A task v2's attachments are bound to the workflow run it executes as, not to task_id.
    if task_v2.workflow_run_id:
        await uploaded_file_service.delete_files_attached_to_run(run_id=task_v2.workflow_run_id)
    return transitioned


async def _live_execution_sends_final_webhook(before_cancel: WorkflowRun, after_cancel: WorkflowRun) -> bool:
    # A retried cancel reads the row its first request already canceled, while the run it stopped may still be live.
    retried_cancel_of_started_run = (
        before_cancel.status == WorkflowRunStatus.canceled and before_cancel.started_at is not None
    )
    if (
        before_cancel.status not in (WorkflowRunStatus.running, WorkflowRunStatus.paused)
        and not retried_cancel_of_started_run
    ):
        return False
    if after_cancel.status != WorkflowRunStatus.canceled:
        return False
    live_since = to_naive_utc(before_cancel.started_at or before_cancel.created_at)
    if live_since is None or naive_utc_now() - live_since > CANCEL_SENDS_FINAL_WEBHOOK_AFTER_RUNNING:
        return False
    return await AsyncExecutorFactory.get_executor().sends_final_webhook_after_cancel(before_cancel)


async def cancel_workflow_run(
    workflow_run_id: str,
    organization_id: str | None = None,
    api_key: str | None = None,
    on_transition: Callable[[], Awaitable[None]] | None = None,
    audit_actor: RequestPrincipal | None = None,
) -> None:
    workflow_run = await app.DATABASE.workflow_runs.get_workflow_run(
        workflow_run_id=workflow_run_id,
        organization_id=organization_id,
    )
    if not workflow_run:
        raise WorkflowRunNotFound(workflow_run_id=workflow_run_id)
    before_cancel = workflow_run

    # get all the child workflow runs and cancel them
    child_workflow_runs = await app.DATABASE.workflow_runs.get_workflow_runs_by_parent_workflow_run_id(
        parent_workflow_run_id=workflow_run_id,
        organization_id=organization_id,
    )
    latest_child_attempts = await app.DATABASE.workflow_run_attempts.get_latest_attempts_for_runs(
        [child.workflow_run_id for child in child_workflow_runs if child.status.is_final()]
    )
    for child_workflow_run in child_workflow_runs:
        latest_child_attempt = latest_child_attempts.get(child_workflow_run.workflow_run_id)
        if latest_child_attempt is not None and is_retry_pending(
            child_workflow_run.status, child_workflow_run.finished_at, latest_child_attempt
        ):
            await cancel_workflow_run(child_workflow_run.workflow_run_id, organization_id, api_key=api_key)
            continue
        if child_workflow_run.status not in [
            WorkflowRunStatus.running,
            WorkflowRunStatus.created,
            WorkflowRunStatus.queued,
            WorkflowRunStatus.paused,
        ]:
            continue
        await app.WORKFLOW_SERVICE.mark_workflow_run_as_canceled(
            child_workflow_run.workflow_run_id, requested_externally=True
        )

    attempt_rows = await app.DATABASE.workflow_run_attempts.get_attempts(workflow_run_id)
    if workflow_run.status.is_final() and attempt_rows:
        latest_attempt = max(attempt_rows, key=lambda attempt: attempt.attempt_number)
        await app.DATABASE.workflow_run_attempts.revoke_or_abandon_attempt(
            workflow_run_id=workflow_run_id,
            attempt_number=latest_attempt.attempt_number,
            decision="revoked",
            reason="cancel",
        )
        workflow_run = (
            await app.DATABASE.workflow_runs.get_workflow_run(
                workflow_run_id=workflow_run_id,
                organization_id=organization_id,
            )
            or workflow_run
        )

    cancel_kwargs: dict[str, Any] = {}
    if on_transition is not None:
        cancel_kwargs["on_transition"] = on_transition
    if audit_actor is not None:
        cancel_kwargs["audit_actor"] = audit_actor
    workflow_run = await app.WORKFLOW_SERVICE.mark_workflow_run_as_canceled(
        workflow_run_id, requested_externally=True, **cancel_kwargs
    )
    attempt_rows = await app.DATABASE.workflow_run_attempts.get_attempts(workflow_run_id)
    if attempt_rows:
        decision = await get_recorded_decision(workflow_run_id)
        if decision is None:
            attempt_number = max(attempt_rows, key=lambda attempt: attempt.attempt_number).attempt_number
            decision = RetryDecision(False, attempt_number, 0, True, "cancel")
        attempt = next((row for row in attempt_rows if row.attempt_number == decision.attempt_number), None)
        side_effects_claim_at = getattr(attempt, "side_effects_released_at", None)
        if isinstance(side_effects_claim_at, datetime):
            await app.WORKFLOW_SERVICE._run_terminal_side_effects_with_retries(
                workflow_run,
                decision,
                api_key=api_key,
                side_effects_claim_at=side_effects_claim_at,
                side_effects_stale_before=naive_utc_now() - timedelta(seconds=LEASE_TAKEOVER_SECONDS),
            )
        else:
            await app.WORKFLOW_SERVICE._run_terminal_side_effects_with_retries(
                workflow_run,
                decision,
                api_key=api_key,
            )
    else:
        await uploaded_file_service.delete_files_attached_to_run(run_id=workflow_run_id)
        # The execution's own webhook after teardown carries the run's downloaded files and recording.
        if await _live_execution_sends_final_webhook(before_cancel, workflow_run):
            LOG.info(
                "Leaving the canceled run's final webhook to its execution",
                workflow_run_id=workflow_run_id,
                status_before_cancel=before_cancel.status,
            )
            return
        await app.WORKFLOW_SERVICE.execute_workflow_webhook(workflow_run, api_key=api_key, finalizer="api_cancel")
        await app.WORKFLOW_SERVICE.run_workflow_run_settled_hook(workflow_run)


async def cancel_run(
    run_id: str,
    organization_id: str | None = None,
    api_key: str | None = None,
    on_transition: Callable[[RunType], Awaitable[None]] | None = None,
    audit_actor: RequestPrincipal | None = None,
) -> bool:
    run = await app.DATABASE.tasks.get_run(run_id, organization_id=organization_id)
    if not run:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Run not found {run_id}",
        )

    transitioned = False

    async def _on_transition() -> None:
        nonlocal transitioned
        transitioned = True
        if on_transition is not None:
            await on_transition(run.task_run_type)

    if run.task_run_type in [
        RunType.task_v1,
        RunType.openai_cua,
        RunType.anthropic_cua,
        RunType.ui_tars,
        RunType.task_v3,
    ]:
        await cancel_task_v1(
            run_id,
            organization_id=organization_id,
            api_key=api_key,
            on_transition=_on_transition,
            audit_actor=audit_actor,
        )
    elif run.task_run_type == RunType.task_v2:
        await cancel_task_v2(
            run_id, organization_id=organization_id, on_transition=_on_transition, audit_actor=audit_actor
        )
    elif run.task_run_type == RunType.workflow_run:
        await cancel_workflow_run(
            run_id,
            organization_id=organization_id,
            api_key=api_key,
            on_transition=_on_transition,
            audit_actor=audit_actor,
        )
    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid run type to cancel: {run.task_run_type}",
        )
    return transitioned


async def bulk_cancel_runs_with_types(
    run_ids: list[str],
    organization_id: str | None = None,
    api_key: str | None = None,
    audit_actor: RequestPrincipal | None = None,
) -> tuple[BulkCancelRunsResponse, list[tuple[str, RunType]]]:
    cancelled: list[tuple[str, RunType]] = []
    failed: list[str] = []

    async def _cancel_one(run_id: str) -> None:
        transitioned_type: RunType | None = None

        async def _record_transition(run_type: RunType) -> None:
            nonlocal transitioned_type
            transitioned_type = run_type

        try:
            transitioned = await cancel_run(
                run_id,
                organization_id=organization_id,
                api_key=api_key,
                on_transition=_record_transition,
                audit_actor=audit_actor,
            )
        except Exception:
            LOG.warning("bulk_cancel_runs: failed to cancel run", run_id=run_id, exc_info=True)
            transitioned = transitioned_type is not None

        if transitioned and transitioned_type is not None:
            cancelled.append((run_id, transitioned_type))
        else:
            failed.append(run_id)

    await asyncio.gather(*[_cancel_one(run_id) for run_id in dict.fromkeys(run_ids)])
    return BulkCancelRunsResponse(cancelled=[run_id for run_id, _ in cancelled], failed=failed), cancelled


async def bulk_cancel_runs(
    run_ids: list[str],
    organization_id: str | None = None,
    api_key: str | None = None,
    audit_actor: RequestPrincipal | None = None,
) -> BulkCancelRunsResponse:
    response, _ = await bulk_cancel_runs_with_types(
        run_ids, organization_id=organization_id, api_key=api_key, audit_actor=audit_actor
    )
    return response


async def retry_run_webhook(
    run_id: str,
    organization_id: str | None = None,
    api_key: str | None = None,
    webhook_url: str | None = None,
    principal: RequestPrincipal | None = None,
) -> RunWebhookReplayResponse:
    """Retry sending the webhook for a run, optionally to a custom URL."""
    if not organization_id:
        raise OrganizationNotFound(organization_id="")
    return await webhook_service.replay_run_webhook(
        organization_id=organization_id,
        run_id=run_id,
        target_url=webhook_url,
        api_key=api_key,
        principal=principal,
    )

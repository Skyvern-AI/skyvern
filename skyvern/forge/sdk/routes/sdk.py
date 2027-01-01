import asyncio
from contextlib import suppress
from typing import Annotated, Any

import structlog
from fastapi import Depends, Header, HTTPException, status

from skyvern.core.script_generations.real_skyvern_page_ai import RealSkyvernPageAi
from skyvern.core.script_generations.script_skyvern_page import ScriptSkyvernPage
from skyvern.exceptions import (
    ActionDeadlineExceeded,
    BrowserSessionNotFound,
    MissingBrowserStatePage,
    MissingElement,
    MissingElementDict,
    ScrapingFailed,
    ScreenshotPageHasNoDrawnArea,
    ScreenshotTargetClosed,
    SkyvernActionFailed,
    SkyvernHTTPException,
    TaskTerminationError,
)
from skyvern.forge import app
from skyvern.forge.sdk.api.files import uploaded_file_id_for_local_uri, validate_download_url
from skyvern.forge.sdk.api.llm.us_only import hold_context_to_us_only
from skyvern.forge.sdk.artifact.models import ArtifactType
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.core.skyvern_context import SkyvernContext
from skyvern.forge.sdk.db import unstored_run_texts
from skyvern.forge.sdk.db.enums import TaskType, WorkflowRunTriggerType
from skyvern.forge.sdk.models import Step
from skyvern.forge.sdk.routes.routers import base_router
from skyvern.forge.sdk.schemas.organizations import Organization
from skyvern.forge.sdk.schemas.sdk_actions import (
    ClickAction,
    InputTextAction,
    RunSdkActionRequest,
    RunSdkActionResponse,
    SelectOptionAction,
    UploadFileAction,
)
from skyvern.forge.sdk.schemas.tasks import TaskStatus
from skyvern.forge.sdk.services import org_auth_service
from skyvern.forge.sdk.workflow.models.workflow import WorkflowRequestBody
from skyvern.schemas.workflows import BlockType, WorkflowStatus
from skyvern.webeye.browser_state import BrowserState
from skyvern.webeye.run_network_recording import RunNetworkRecording, run_recording

LOG = structlog.get_logger()

# Concurrent run_action calls can share a client-provided workflow_run_id on this process-global
# manager, so the run-context must survive until the LAST sibling finishes. Reference-count it here
# rather than only tearing down self-created runs — a client-provided run's context was otherwise
# never removed, leaving a permanent liveness ghost that would veto a real run's terminal browser
# close. No await separates an inc from its matching dec, so a plain dict is race-free.
_sdk_action_context_refcounts: dict[str, int] = {}

_recording_stores: set[asyncio.Task[None]] = set()


async def _resolve_sdk_action_attempt_number(workflow_run_id: str) -> int:
    """A run live in this process knows its attempt; one owned elsewhere needs the durable rows."""
    if app.WORKFLOW_CONTEXT_MANAGER.has_workflow_run_context(workflow_run_id):
        return app.WORKFLOW_CONTEXT_MANAGER.get_attempt_number(workflow_run_id)
    attempts = await app.DATABASE.workflow_run_attempts.get_attempts(workflow_run_id)
    return max((row.attempt_number for row in attempts), default=1)


def _acquire_sdk_action_context(workflow_run_id: str) -> None:
    _sdk_action_context_refcounts[workflow_run_id] = _sdk_action_context_refcounts.get(workflow_run_id, 0) + 1


def _release_sdk_action_context(workflow_run_id: str) -> bool:
    """Decrement the refcount; return True when this was the last live SDK action for the run."""
    remaining = _sdk_action_context_refcounts.get(workflow_run_id, 0) - 1
    if remaining <= 0:
        _sdk_action_context_refcounts.pop(workflow_run_id, None)
        return True
    _sdk_action_context_refcounts[workflow_run_id] = remaining
    return False


async def _store_sdk_action_recording(browser_state: BrowserState, step: Step, workflow_run_id: str) -> None:
    try:
        har_data = await app.BROWSER_MANAGER.get_har_data(browser_state, task_id=step.task_id)
        if har_data:
            # on_run_har_captured doesn't get it: that takes no recording of a browser that was open before its run.
            await app.ARTIFACT_MANAGER.create_task_archive(
                step, {"har.har": (ArtifactType.HAR, har_data)}, workflow_run_id=workflow_run_id
            )
    except Exception:
        LOG.warning("Failed to store the network recording of an SDK action", task_id=step.task_id, exc_info=True)


def _end_sdk_action_recording(
    browser_state: BrowserState | None, step: Step, workflow_run_id: str
) -> RunNetworkRecording | None:
    """The browser stays open after an action, so its network recording ends here. The file is masked and stored in the
    background, because the caller should not wait for that."""
    if browser_state is None or (recording := run_recording(browser_state, step.task_id)) is None:
        return None
    store = asyncio.create_task(_store_sdk_action_recording(browser_state, step, workflow_run_id))
    _recording_stores.add(store)
    store.add_done_callback(_recording_stores.discard)
    return recording


@base_router.post(
    "/sdk/run_action",
    response_model=RunSdkActionResponse,
    summary="Run an SDK action",
    description="Execute a single SDK action with the specified parameters",
    tags=["SDK"],
    openapi_extra={
        "x-excluded": True,
        "x-fern-sdk-method-name": "run_sdk_action",
    },
)
@base_router.post("/sdk/run_action/", include_in_schema=False)
async def run_sdk_action(
    action_request: RunSdkActionRequest,
    organization: Organization = Depends(org_auth_service.get_current_org),
    user_id: str | None = Depends(org_auth_service.get_current_user_id_or_none),
    x_skyvern_use_tab_at_url: Annotated[bool, Header(include_in_schema=False)] = False,
) -> RunSdkActionResponse:
    """Execute a single SDK action with the specified parameters."""
    # The whole action runs on this process's event loop, so the cap is taken before any database
    # write or page work: an organization over its cap costs a rejected request, not a started one.
    async with app.RATE_LIMITER.limit_sdk_action_concurrency(organization.organization_id):
        # Not the API permission checker: on older billing plans it demands a whole run's worth of credits.
        try:
            await app.AGENT_FUNCTION.validate_task_execution(organization_id=organization.organization_id)
        except TaskTerminationError:
            raise HTTPException(status_code=status.HTTP_402_PAYMENT_REQUIRED, detail="Not enough credit balance.")
        with unstored_run_texts.forgotten_at_exit():
            return await _run_sdk_action(
                action_request, organization, created_by=user_id, use_tab_at_url=x_skyvern_use_tab_at_url
            )


async def _run_sdk_action(
    action_request: RunSdkActionRequest,
    organization: Organization,
    created_by: str | None = None,
    use_tab_at_url: bool = False,
) -> RunSdkActionResponse:
    LOG.info(
        "Running SDK action",
        organization_id=organization.organization_id,
        action_type=action_request.action.type,
    )

    organization_id = organization.organization_id
    browser_session_id = action_request.browser_session_id
    browser_address = action_request.browser_address
    action = action_request.action

    # Check session ownership before storing a task so a failed lookup leaves no unfinished task.
    browser_session = None
    if browser_session_id:
        browser_session = await app.DATABASE.browser_sessions.get_persistent_browser_session(
            browser_session_id, organization_id
        )
        if not browser_session:
            raise BrowserSessionNotFound(browser_session_id)

    # Use existing workflow_run_id if provided, otherwise create a new one
    created_workflow_run = not action_request.workflow_run_id
    if action_request.workflow_run_id:
        workflow_run = await app.DATABASE.workflow_runs.get_workflow_run(
            workflow_run_id=action_request.workflow_run_id,
            organization_id=organization_id,
        )
        if not workflow_run:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Workflow run {action_request.workflow_run_id} not found",
            )
        workflow = await app.DATABASE.workflows.get_workflow(
            workflow_id=workflow_run.workflow_id,
            organization_id=organization_id,
        )
        if not workflow:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Workflow {workflow_run.workflow_id} not found",
            )
        task_type = TaskType.general
        # Only the minting branch below creates a synthetic_sdk_action task, so a client cannot claim a run it did
        # not get from this route.
        run_minted_by_sdk_action = await app.DATABASE.tasks.workflow_run_has_synthetic_sdk_action_task(
            workflow_run_id=workflow_run.workflow_run_id,
            organization_id=organization_id,
        )
    else:
        workflow = await app.WORKFLOW_SERVICE.create_empty_workflow(
            organization,
            title="SDK Workflow",
            status=WorkflowStatus.auto_generated,
        )
        workflow_run = await app.WORKFLOW_SERVICE.setup_workflow_run(
            request_id=None,
            workflow_request=WorkflowRequestBody(
                browser_session_id=browser_session_id,
                browser_address=browser_address,
            ),
            workflow_permanent_id=workflow.workflow_permanent_id,
            organization=organization,
            version=None,
            trigger_type=WorkflowRunTriggerType.api,
            created_by=created_by,
        )
        task_type = TaskType.synthetic_sdk_action
        run_minted_by_sdk_action = True

    attempt_number = await _resolve_sdk_action_attempt_number(workflow_run.workflow_run_id)
    task = await app.DATABASE.tasks.create_task(
        organization_id=organization_id,
        url=action_request.url,
        navigation_goal=action.get_navigation_goal(),
        navigation_payload=action.get_navigation_payload(),
        data_extraction_goal=None,
        title=f"SDK Action Task: {action_request.action.type}",
        workflow_run_id=workflow_run.workflow_run_id,
        browser_session_id=browser_session_id,
        browser_address=browser_address,
        task_type=task_type,
        attempt_number=attempt_number,
    )

    if created_workflow_run:
        workflow_run = await app.WORKFLOW_SERVICE.mark_workflow_run_as_completed(
            workflow_run_id=workflow_run.workflow_run_id,
        )

    step = await app.DATABASE.tasks.create_step(
        task.task_id,
        order=0,
        retry_index=0,
        organization_id=organization.organization_id,
    )

    await app.DATABASE.observer.create_workflow_run_block(
        workflow_run_id=workflow_run.workflow_run_id,
        organization_id=organization_id,
        block_type=BlockType.ACTION,
        task_id=task.task_id,
        attempt_number=attempt_number,
    )

    _acquire_sdk_action_context(workflow_run.workflow_run_id)
    # Nested finally: the OUTERMOST finally releases the ownership refcount with no await before
    # it, so it runs even when initialize_workflow_run_context fails/is cancelled or the
    # upload-drain await below is cancelled. Otherwise a client-provided run id could leak its
    # refcount and leave a permanent liveness ghost that vetoes a real run's terminal browser
    # close.
    try:
        if browser_session_id:
            try:
                # The synthetic run owns no session lease. Await its first stamp before context setup or
                # browser work; the initial write is also part of the task's handled failure span.
                await app.BROWSER_MANAGER.begin_session_activity_renewal(browser_session_id)
            except Exception as e:
                await app.DATABASE.tasks.update_task(
                    task_id=task.task_id,
                    organization_id=organization_id,
                    status=TaskStatus.failed,
                    failure_reason=str(e),
                )
                raise

        try:
            await app.WORKFLOW_CONTEXT_MANAGER.initialize_workflow_run_context(
                organization,
                workflow_run.workflow_run_id,
                workflow.title,
                workflow.workflow_id,
                workflow.workflow_permanent_id,
                [],
                [],
                [],
                [],
                None,
                workflow,
                mask_secrets=getattr(workflow, "mask_secrets", False),
                attempt_number=attempt_number,
            )
        except (PermissionError, SkyvernHTTPException, HTTPException) as exc:
            await app.DATABASE.tasks.update_task(
                task_id=task.task_id,
                organization_id=organization_id,
                status=TaskStatus.failed,
                failure_reason=str(exc),
            )
            raise

        context = skyvern_context.ensure_context()
        skyvern_context.replace(
            action_context := SkyvernContext(
                request_id=context.request_id,
                organization_id=task.organization_id,
                org_age=context.org_age
                if context.org_age is not None
                else skyvern_context.compute_org_age(organization.created_at),
                task_id=task.task_id,
                step_id=step.step_id,
                browser_session_id=browser_session_id,
                max_screenshot_scrolls=task.max_screenshot_scrolls,
                workflow_id=workflow.workflow_id,
                workflow_permanent_id=workflow.workflow_permanent_id,
                workflow_run_id=workflow_run.workflow_run_id,
                workflow_run_is_synthetic=created_workflow_run,
                is_sdk_inline_action=True,
                workflow_run_minted_by_sdk_action=run_minted_by_sdk_action,
                recorded_task_id=task.task_id,
                inline_action_url=action_request.url if use_tab_at_url else None,
                inline_action_keeps_front=browser_session is not None and browser_session.runnable_id is not None,
            )
        )
        hold_context_to_us_only(organization)
        result: Any | None = None
        try:
            scraped_page = await ScriptSkyvernPage.create_scraped_page(browser_session_id=browser_session_id)
            page = await scraped_page._browser_state.must_get_working_page()
            page_ai = RealSkyvernPageAi(scraped_page, page)

            if action.type == "ai_click":
                result = await page_ai.ai_click(
                    selector=action.selector,
                    intention=action.intention,
                    data=action.data,
                    timeout=action.timeout,
                )
            elif action.type == "ai_input_text":
                result = await page_ai.ai_input_text(
                    selector=action.selector,
                    value=action.value,
                    intention=action.intention,
                    data=action.data,
                    totp_identifier=action.totp_identifier,
                    totp_url=action.totp_url,
                    timeout=action.timeout,
                )
            elif action.type == "ai_select_option":
                result = await page_ai.ai_select_option(
                    selector=action.selector,
                    value=action.value,
                    intention=action.intention,
                    data=action.data,
                    timeout=action.timeout,
                )
            elif action.type == "ai_upload_file":
                # The id only clears this gate; the original URI travels on because the upload handler
                # matches it against the task payload, and download_file maps it to the id again.
                gate_url = action.file_url
                if gate_url:
                    gate_url = await uploaded_file_id_for_local_uri(gate_url, organization_id) or gate_url
                if gate_url and not validate_download_url(gate_url, organization_id=organization_id):
                    raise HTTPException(status_code=400, detail="Unsupported file url")
                result = await page_ai.ai_upload_file(
                    selector=action.selector,
                    files=action.file_url,
                    intention=action.intention,
                    data=action.data,
                    timeout=action.timeout,
                )
            elif action.type == "ai_act":
                await page_ai.ai_act(
                    prompt=action.intention,
                )
                result = None
            elif action.type == "extract":
                extract_result = await page_ai.ai_extract(
                    prompt=action.prompt,
                    schema=action.extract_schema,
                    error_code_mapping=action.error_code_mapping,
                    intention=action.intention,
                    data=action.data,
                )
                result = extract_result
            elif action.type == "locate_element":
                xpath_result = await page_ai.ai_locate_element(
                    prompt=action.prompt,
                )
                result = xpath_result
            elif action.type == "validate":
                validation_result = await page_ai.ai_validate(
                    prompt=action.prompt,
                    model=action.model,
                )
                result = validation_result
            elif action.type == "prompt":
                prompt_result = await page_ai.ai_prompt(
                    prompt=action.prompt,
                    schema=action.response_schema,
                    model=action.model,
                )
                result = prompt_result
            await app.DATABASE.tasks.update_task(
                task_id=task.task_id,
                organization_id=organization_id,
                status=TaskStatus.completed,
            )
        except ScrapingFailed as e:
            await app.DATABASE.tasks.update_task(
                task_id=task.task_id,
                organization_id=organization_id,
                status=TaskStatus.failed,
                failure_reason=str(e.reason) if e.reason else str(e),
            )
            LOG.warning(
                "SDK action failed due to scraping error",
                action_type=action.type,
                error=str(e),
            )
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=e.reason or str(e))
        except SkyvernActionFailed as e:
            await app.DATABASE.tasks.update_task(
                task_id=task.task_id,
                organization_id=organization_id,
                status=TaskStatus.failed,
                failure_reason=e.reason,
            )
            LOG.warning(
                "SDK action failed",
                action_type=action.type,
                failure_reason=e.reason,
            )
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=e.reason)
        except ScreenshotTargetClosed as e:
            await app.DATABASE.tasks.update_task(
                task_id=task.task_id,
                organization_id=organization_id,
                status=TaskStatus.failed,
                failure_reason=str(e),
            )
            LOG.warning(
                "SDK action failed because the browser target was closed",
                action_type=action.type,
                browser_session_id=browser_session_id,
                error=str(e),
            )
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="The browser page, context or browser was closed before the action could complete.",
            )
        # Deliberately narrower than FailedToTakeScreenshot, which also wraps renderer crashes and
        # protocol errors — those are ours to fix, so they keep reaching the catch-all as 5xx.
        except ScreenshotPageHasNoDrawnArea as e:
            await app.DATABASE.tasks.update_task(
                task_id=task.task_id,
                organization_id=organization_id,
                status=TaskStatus.failed,
                failure_reason=str(e),
            )
            LOG.warning(
                "SDK action failed because the page had no drawn area to capture",
                action_type=action.type,
                browser_session_id=browser_session_id,
                error=str(e),
            )
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="The page had no drawn area to capture for the action. Its viewport may have collapsed to zero.",
            )
        except MissingBrowserStatePage as e:
            await app.DATABASE.tasks.update_task(
                task_id=task.task_id,
                organization_id=organization_id,
                status=TaskStatus.failed,
                failure_reason=str(e),
            )
            LOG.warning(
                "SDK action failed because the browser had no page left to act on",
                action_type=action.type,
                browser_session_id=browser_session_id,
                error=str(e),
            )
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="The browser had no page left to act on before the action could complete.",
            )
        except (MissingElement, MissingElementDict) as e:
            await app.DATABASE.tasks.update_task(
                task_id=task.task_id,
                organization_id=organization_id,
                status=TaskStatus.failed,
                failure_reason=str(e),
            )
            LOG.warning(
                "SDK action failed because the target element was not on the page",
                action_type=action.type,
                browser_session_id=browser_session_id,
                error=str(e),
                error_type=type(e).__name__,
                selector_supplied=(
                    isinstance(action, (ClickAction, InputTextAction, SelectOptionAction, UploadFileAction))
                    and bool(action.selector)
                ),
            )
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=(
                    "The chosen element is not in the page's current snapshot. "
                    "Retry the action or describe the target more specifically."
                    if isinstance(e, MissingElementDict)
                    else "The element the action targeted was not found on the page. An earlier action may have removed it."
                ),
            )
        except ActionDeadlineExceeded as e:
            await app.DATABASE.tasks.update_task(
                task_id=task.task_id,
                organization_id=organization_id,
                status=TaskStatus.failed,
                failure_reason=str(e),
            )
            LOG.warning(
                "SDK action failed because the browser did not answer before its deadline",
                action_type=action.type,
                browser_session_id=browser_session_id,
                error=str(e),
            )
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail="The browser did not answer before the action's deadline.",
            )
        except SkyvernHTTPException as e:
            await app.DATABASE.tasks.update_task(
                task_id=task.task_id,
                organization_id=organization_id,
                status=TaskStatus.failed,
                failure_reason=str(e),
            )
            LOG.warning(
                "SDK action failed with a typed HTTP error",
                action_type=action.type,
                status_code=e.status_code,
                error=str(e),
            )
            raise
        except Exception as e:
            await app.DATABASE.tasks.update_task(
                task_id=task.task_id,
                organization_id=organization_id,
                status=TaskStatus.failed,
                failure_reason=str(e),
            )
            LOG.error(
                "SDK action failed",
                action_type=action.type,
                error=str(e),
                exc_info=True,
            )
            raise
        finally:
            # The run's live picture keeps this context after the answer.
            action_context.inline_action_url = action_context.inline_action_page = None
            recording = _end_sdk_action_recording(
                action_context.recorded_browser_state, step, workflow_run.workflow_run_id
            )
            # This route runs the whole mini-task in-process, so nothing in the worker lifecycle
            # ever drains its artifact uploads / step archives (SKY-12524). Best-effort: this drain
            # await may itself be cancelled — the run-context release lives in the OUTER finally so it
            # still runs in that case.
            try:
                await app.ARTIFACT_MANAGER.wait_for_upload_aiotasks([task.task_id])
            except Exception:
                LOG.warning("Failed to drain artifact uploads for SDK action", task_id=task.task_id, exc_info=True)
            try:
                if recording is not None:
                    # With the answer the caller uses the browser again, and that traffic is not the action's.
                    with suppress(Exception):
                        await recording.finish()
            finally:
                skyvern_context.reset()

        return RunSdkActionResponse(
            workflow_run_id=workflow_run.workflow_run_id,
            result=result,
        )
    finally:
        if browser_session_id:
            app.BROWSER_MANAGER.end_session_activity_renewal(browser_session_id)
        # Remove the run-context only once the last concurrent run_action for this run finishes.
        # A client-provided workflow_run_id is shared across sibling calls, so an unconditional
        # removal would yank the context out from under an in-flight sibling; never removing it
        # left a permanent liveness ghost. The refcount resolves both.
        if _release_sdk_action_context(workflow_run.workflow_run_id):
            app.WORKFLOW_CONTEXT_MANAGER.remove_workflow_run_context(workflow_run.workflow_run_id)

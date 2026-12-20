import typing as t
from http import HTTPStatus

import structlog
from fastapi import BackgroundTasks, Request

from skyvern.exceptions import OutputParameterNotFound, SkyvernHTTPException, WorkflowNotFound
from skyvern.forge import app
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.db.enums import WorkflowRunTriggerType
from skyvern.forge.sdk.executor.factory import AsyncExecutorFactory
from skyvern.forge.sdk.schemas.organizations import Organization
from skyvern.forge.sdk.workflow.models.parameter import OutputParameter
from skyvern.forge.sdk.workflow.models.workflow import WorkflowRequestBody, WorkflowRun
from skyvern.schemas.runs import BlockRunRequest, read_browser_type
from skyvern.services import workflow_service
from skyvern.webeye.real_browser_manager import (
    SelectedBrowserTypeUnsupportedError,
    ensure_runtime_supports_browser_type,
)

LOG = structlog.get_logger()


async def validate_block_labels(
    workflow_permanent_id: str,
    organization_id: str,
    block_labels: list[str],
) -> None:
    """
    Validate that all block labels exist in the workflow.
    This should be called BEFORE creating a workflow run to prevent orphaned runs.
    """
    workflow = await app.DATABASE.workflows.get_workflow_by_permanent_id(
        workflow_permanent_id=workflow_permanent_id,
        organization_id=organization_id,
    )

    if not workflow:
        raise WorkflowNotFound(workflow_permanent_id=workflow_permanent_id)

    for block_label in block_labels:
        if not workflow.get_output_parameter(block_label):
            raise OutputParameterNotFound(block_label=block_label, workflow_permanent_id=workflow_permanent_id)


async def ensure_workflow_run(
    organization: Organization,
    template: bool,
    workflow_permanent_id: str,
    block_run_request: BlockRunRequest,
    x_max_steps_override: int | None = None,
    trigger_type: WorkflowRunTriggerType | None = None,
    created_by: str | None = None,
    workflow_run_id: str | None = None,
) -> WorkflowRun:
    if block_run_request.desktop_machine_id is not None and workflow_run_id is None:
        # Only a start that bound the run id to the machine first may carry a target; any other would run hosted.
        raise SkyvernHTTPException("desktop_machine_id is not accepted here.", HTTPStatus.BAD_REQUEST)
    context = skyvern_context.ensure_context()

    # Fail fast before the block run is prepared/persisted: reject an explicit browser_type this runtime
    # cannot honor with a 4xx (the same predicate and contract as the run_workflow ingress), rather than
    # persisting the debugger run and only rejecting at launch. No-op when unset or on a supporting runtime.
    try:
        ensure_runtime_supports_browser_type(read_browser_type(block_run_request))
    except SelectedBrowserTypeUnsupportedError as e:
        raise SkyvernHTTPException(str(e), HTTPStatus.BAD_REQUEST) from e

    legacy_workflow_request = WorkflowRequestBody(
        data=block_run_request.parameters,
        proxy_location=block_run_request.proxy_location,
        webhook_callback_url=block_run_request.webhook_url,
        totp_identifier=block_run_request.totp_identifier,
        totp_verification_url=block_run_request.totp_url,
        browser_session_id=block_run_request.browser_session_id,
        browser_profile_id=block_run_request.browser_profile_id,
        # Forward the explicit engine so the block run executes in the selected browser_type instead of
        # dropping it and inheriting the workflow default (which mismatched BlockRunResponse's echo).
        # BlockRunRequest already rejects browser_type + an attached session/address at ingress, so this
        # never reaches the WorkflowRequestBody attach-conflict validator with both set.
        browser_type=block_run_request.browser_type,
        start_fresh_browser=block_run_request.start_fresh_browser,
        reuse_browser_session=block_run_request.reuse_browser_session,
        max_screenshot_scrolls=block_run_request.max_screenshot_scrolls,
        extra_http_headers=block_run_request.extra_http_headers,
    )

    workflow_run = await workflow_service.prepare_workflow(
        workflow_id=workflow_permanent_id,
        organization=organization,
        workflow_request=legacy_workflow_request,
        template=template,
        version=None,
        max_steps=x_max_steps_override,
        request_id=context.request_id,
        debug_session_id=block_run_request.debug_session_id,
        code_gen=block_run_request.code_gen,
        trigger_type=trigger_type,
        block_scoped=True,
        created_by=created_by,
        workflow_run_id=workflow_run_id,
    )

    return workflow_run


async def execute_blocks(
    request: Request,
    background_tasks: BackgroundTasks,
    api_key: str,
    block_labels: list[str],
    workflow_id: str,
    workflow_run_id: str,
    workflow_permanent_id: str,
    organization: Organization,
    user_id: str,
    browser_session_id: str | None = None,
    debug_session_id: str | None = None,
    block_outputs: dict[str, t.Any] | None = None,
) -> None:
    """
    Runs one or more blocks of a workflow.
    """

    workflow = await app.DATABASE.workflows.get_workflow_by_permanent_id(
        workflow_permanent_id=workflow_id,
        organization_id=organization.organization_id,
    )

    if not workflow:
        raise WorkflowNotFound(workflow_permanent_id=workflow_id)

    block_output_parameters: dict[str, OutputParameter] = {}

    for block_label in block_labels:
        output_parameter = workflow.get_output_parameter(block_label)

        if not output_parameter:
            raise OutputParameterNotFound(block_label=block_label, workflow_permanent_id=workflow_id)

        block_output_parameters[block_label] = output_parameter

    # block_runs is keyed on workflow_run_id, so a run of several blocks records its last one.
    if block_labels:
        await app.DATABASE.debug.create_block_run(
            organization_id=organization.organization_id,
            user_id=user_id,
            block_label=block_labels[-1],
            output_parameter_id=block_output_parameters[block_labels[-1]].output_parameter_id,
            workflow_run_id=workflow_run_id,
        )

    LOG.info(
        "Executing block(s)",
        organization_id=organization.organization_id,
        workflow_run_id=workflow_run_id,
        workflow_permanent_id=workflow_permanent_id,
        debug_session_id=debug_session_id,
        block_labels=block_labels,
        block_output_count=len(block_outputs or {}),
    )

    try:
        workflow_run = await app.DATABASE.workflow_runs.get_workflow_run(
            workflow_run_id=workflow_run_id,
            organization_id=organization.organization_id,
        )
        saved_workflow = await app.DATABASE.workflows.get_workflow_for_workflow_run(
            workflow_run_id=workflow_run_id,
            organization_id=organization.organization_id,
        )
        if (
            workflow_run is not None
            and saved_workflow is not None
            and workflow_run.workflow_run_id == workflow_run_id
            and workflow_run.organization_id == organization.organization_id
            and saved_workflow.organization_id == organization.organization_id
            and saved_workflow.workflow_id == workflow_run.workflow_id
            and not workflow_run.row_write_unconfirmed
        ):
            await app.AGENT_FUNCTION.prepare_powerbi_query_hop_tokens(
                workflow_run=workflow_run, workflow=saved_workflow
            )
            await app.AGENT_FUNCTION.prepare_gmail_hop_tokens(workflow_run=workflow_run, workflow=saved_workflow)
            await app.AGENT_FUNCTION.prepare_google_drive_hop_tokens(workflow_run=workflow_run, workflow=saved_workflow)
    except Exception as exc:  # noqa: BLE001 - a missing capability must not prevent editor dispatch.
        LOG.warning("Could not prepare Power BI hop for block run", error_type=type(exc).__name__)

    await AsyncExecutorFactory.get_executor().execute_workflow(
        request=request,
        background_tasks=background_tasks,
        organization=organization,
        workflow_id=workflow_id,
        workflow_run_id=workflow_run_id,
        workflow_permanent_id=workflow_permanent_id,
        max_steps_override=None,
        browser_session_id=browser_session_id,
        api_key=api_key,
        block_labels=block_labels,
        block_outputs=block_outputs,
    )

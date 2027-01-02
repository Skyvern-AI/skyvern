from __future__ import annotations

import asyncio
from datetime import timedelta
from uuid import uuid4

from agents import function_tool
from agents.tool_context import ToolContext
from fastapi import HTTPException, status
from pydantic import JsonValue, ValidationError

from skyvern.exceptions import SkyvernHTTPException, get_user_facing_exception_message
from skyvern.forge import app
from skyvern.forge.sdk.ember.ask_user import (
    WORKFLOW_COPY_TOOL_NAME,
    QuestionInteraction,
    WorkflowCopyReview,
    wait_for_interaction,
)
from skyvern.forge.sdk.ember.context import EmberContext
from skyvern.forge.sdk.services.request_principal import (
    RequestPrincipal,
    enforce_principal_role,
    get_request_principal,
)
from skyvern.forge.sdk.workflow.models.workflow import Workflow

from .errors import ember_tool_failure, finish_tool_call
from .guardrails import _authority_tool_error
from .mcp_hooks import _chat_has_pending_proposal

SOURCE_NAMING_WAIT = timedelta(seconds=10)
SOURCE_UNAVAILABLE = "This saved agent was not found, or you do not have access to it, so it was not copied."
SOURCE_CHANGED = (
    "This agent changed after the card appeared, so it was not copied. Choose Don't copy, then ask Ember again."
)

TOOL_DESCRIPTION = (
    "Copy one of this organization's saved workflows into a new, separate workflow, after the user approves on a card "
    "in this chat. The source is this chat's own workflow when `workflow_permanent_id` is null; to copy another one, "
    "pass its wpid_... value. The card names the source and its version, and the call waits for the user's answer. The "
    "copy is made from the latest saved version, so unsaved changes are not in it, and hidden header values are left "
    "blank in it. The source and this chat's workflow do not change; once the copy is saved, the user's app leaves "
    "this chat and opens the new workflow with its own Ember chat.\n"
    "Returns `copied`: true with the new workflow's `copy_workflow_permanent_id`, false when the user declined or the "
    "save was refused (`failure` gives the reason), and null when the save's result is not known. It does not say "
    "whether the user's screen opened the copy."
)


async def authorize_workflow_copy(
    principal: RequestPrincipal | None, organization_id: str, workflow_permanent_id: str
) -> Workflow:
    await enforce_principal_role(principal, "workflow.create")
    unavailable = HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=SOURCE_UNAVAILABLE)
    try:
        await app.AGENT_FUNCTION.enforce_folder_access(
            principal, "workflow.read", {"workflow_permanent_id": workflow_permanent_id}
        )
    except HTTPException as exc:
        if exc.status_code != status.HTTP_403_FORBIDDEN:
            raise
        raise unavailable from exc
    source = await app.DATABASE.workflows.get_workflow_by_permanent_id(
        workflow_permanent_id=workflow_permanent_id, organization_id=organization_id
    )
    if source is None:
        raise unavailable
    return source


async def recheck_workflow_copy(
    principal: RequestPrincipal | None, organization_id: str, review: WorkflowCopyReview
) -> None:
    """Refuse an approval unless the approver may still copy exactly the saved version the card showed."""
    source = await authorize_workflow_copy(principal, organization_id, review.workflow_permanent_id)
    if (source.workflow_id, source.version, source.modified_at) != (
        review.workflow_id,
        review.version,
        review.modified_at,
    ):
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=SOURCE_CHANGED)


def copy_refusal(error: Exception) -> str | None:
    """Why the save was refused, or None when the error can follow a committed save."""
    if isinstance(error, ValidationError):
        # An error of the whole document has no field.
        return "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}".removeprefix(": ") for e in error.errors())
    if isinstance(error, HTTPException) and error.status_code < 500:
        return str(error.detail.get("message", error.detail) if isinstance(error.detail, dict) else error.detail)
    if isinstance(error, SkyvernHTTPException) and error.status_code < 500:
        return get_user_facing_exception_message(error)
    return None


async def copy_saved_workflow(
    ctx: EmberContext, *, tool_call_id: str, workflow_permanent_id: str
) -> dict[str, JsonValue]:
    if workflow_permanent_id == ctx.workflow_permanent_id and ctx.agent_naming_task is not None:
        # The turn's background rename changes the row, which would make the card stale while the user reads it.
        await asyncio.wait({ctx.agent_naming_task}, timeout=SOURCE_NAMING_WAIT.total_seconds())
    try:
        source = await authorize_workflow_copy(get_request_principal(), ctx.organization_id, workflow_permanent_id)
    except HTTPException as refused:
        return {"ok": False, "copied": False, "error": copy_refusal(refused) or str(refused)}
    recorded = await wait_for_interaction(
        ctx,
        QuestionInteraction(
            interaction_id=uuid4().hex,
            turn_id=ctx.turn_id,
            tool_call_id=tool_call_id,
            parts=[],
            workflow_copy_review=WorkflowCopyReview(
                workflow_permanent_id=source.workflow_permanent_id,
                workflow_id=source.workflow_id,
                version=source.version,
                workflow_title=source.title,
                modified_at=source.modified_at,
                pending_proposal_excluded=source.workflow_permanent_id == ctx.workflow_permanent_id
                and await _chat_has_pending_proposal(ctx),
            ),
        ),
    )
    return recorded.tool_result()


@function_tool(
    failure_error_function=ember_tool_failure,
    name_override=WORKFLOW_COPY_TOOL_NAME,
    description_override=TOOL_DESCRIPTION,
)
async def copy_saved_workflow_tool(ctx: ToolContext[EmberContext], workflow_permanent_id: str | None = None) -> str:
    arguments: dict[str, JsonValue] = {"workflow_permanent_id": workflow_permanent_id}
    authority_error = _authority_tool_error(ctx.context, WORKFLOW_COPY_TOOL_NAME)
    result: dict[str, JsonValue] = (
        {"ok": False, "copied": False, "error": authority_error}
        if authority_error
        else await copy_saved_workflow(
            ctx.context,
            tool_call_id=ctx.tool_call_id,
            workflow_permanent_id=workflow_permanent_id or ctx.context.workflow_permanent_id,
        )
    )
    return finish_tool_call(ctx.context, WORKFLOW_COPY_TOOL_NAME, arguments, result)

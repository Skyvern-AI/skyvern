import asyncio
import json
from collections.abc import Awaitable, Callable
from inspect import isawaitable
from typing import Any

from skyvern.forge import app
from skyvern.forge.sdk.artifact.models import ArtifactType
from skyvern.forge.sdk.schemas.workflow_runs import WorkflowRunBlock
from skyvern.forge.sdk.services.request_principal import RequestPrincipal, interactive_human_user_id
from skyvern.forge.sdk.workflow.context_manager import WorkflowRunContext
from skyvern.schemas.workflows import BlockStatus, BlockType
from skyvern.utils.contained_effects import contained_effect

_NAME_LOOKUP_SECONDS = 5


async def store_block_inputs(
    workflow_run_block_id: str,
    organization_id: str | None,
    inputs: dict[str, Any] | Callable[[], dict[str, Any] | Awaitable[dict[str, Any]]],
    context: WorkflowRunContext,
) -> None:
    """Keep what the block was given, with its placeholders filled in and its secrets masked."""
    with contained_effect("store block inputs", workflow_run_block_id=workflow_run_block_id):
        block = await app.DATABASE.observer.get_workflow_run_block(
            workflow_run_block_id, organization_id or context.organization_id
        )
        given = inputs() if callable(inputs) else inputs
        if isawaitable(given):
            given = await given
        await _store(block, await context.mask_secrets_in_data_off_loop(given, redacted_inputs=True))


async def get_open_approval(workflow_run_id: str, organization_id: str) -> WorkflowRunBlock | None:
    """The approval step that a paused run waits for. None once the step has timed out: a run that goes on after that
    stays paused."""
    with contained_effect("find open approval", workflow_run_id=workflow_run_id):
        newest_first = await app.DATABASE.observer.get_workflow_run_blocks(
            workflow_run_id, organization_id, prefer_capped=True
        )
        for block in newest_first:
            if block.block_type == BlockType.HUMAN_INTERACTION and block.status == BlockStatus.running:
                return block
    return None


async def record_answer(
    approval: WorkflowRunBlock | None, organization_id: str, principal: RequestPrincipal | None
) -> None:
    """Keep who answered the approval step."""
    user_id = interactive_human_user_id(principal, organization_id)
    if approval is None or user_id is None:
        return
    with contained_effect("record answer", workflow_run_block_id=approval.workflow_run_block_id):
        async with asyncio.timeout(_NAME_LOOKUP_SECONDS):
            name = await app.AGENT_FUNCTION.user_display_name(user_id)
        if name:
            await _store(approval, {"decided_by": name})


async def _store(block: WorkflowRunBlock, inputs: dict[str, Any]) -> None:
    await app.ARTIFACT_MANAGER.create_workflow_run_block_artifact(
        workflow_run_block=block,
        artifact_type=ArtifactType.BLOCK_INPUTS,
        data=json.dumps(inputs, ensure_ascii=False).encode(),
    )

"""A save may name only trigger targets and browser profiles its organization can see: a create clears an unknown id
with a notice, so a copy from another organization still saves, and an update refuses a new or changed one."""

from __future__ import annotations

from collections.abc import Iterator

from skyvern.exceptions import InvalidWorkflowReferenceId
from skyvern.forge import app
from skyvern.forge.sdk.services.request_principal import get_request_principal
from skyvern.forge.sdk.workflow.models.workflow import CodeBlockWarning
from skyvern.schemas.workflows import REFERENCE_CLEARED_WARNING_CODE, BlockType, WorkflowCreateYAMLRequest

_TRIGGER_TARGET_FIELD = "workflow_permanent_id"
_BROWSER_PROFILE_FIELD = "browser_profile_id"


def _literal_id(value: object) -> str | None:
    if not isinstance(value, str) or not value.strip() or "{{" in value or "{%" in value:
        return None
    return value


def _trigger_blocks(blocks: object, path: str = "workflow_definition.blocks") -> Iterator[tuple[str, object]]:
    """Trigger blocks as models or YAML models, at any loop depth; conditional branches name labels, not blocks."""
    if not isinstance(blocks, list):
        return
    for index, block in enumerate(blocks):
        block_path = f"{path}[{index}]"
        if getattr(block, "block_type", None) == BlockType.WORKFLOW_TRIGGER:
            yield block_path, block
        yield from _trigger_blocks(getattr(block, "loop_blocks", None), f"{block_path}.loop_blocks")


def _trigger_target_ids(blocks: object) -> set[str]:
    return {
        value
        for _, block in _trigger_blocks(blocks)
        if (value := _literal_id(getattr(block, _TRIGGER_TARGET_FIELD, None)))
    }


def names_reference_ids(blocks: object, browser_profile_id: object) -> bool:
    return bool(_trigger_target_ids(blocks)) or _literal_id(browser_profile_id) is not None


async def _unknown_trigger_target_ids(values: set[str], organization_id: str) -> set[str]:
    if not values:
        return set()
    # Folder-aware: a workflow in a folder the caller cannot see counts as missing.
    known = await app.DATABASE.workflows.get_existing_permanent_ids(sorted(values), organization_id)
    return values - known


async def _browser_profile_is_known(browser_profile_id: str, organization_id: str) -> bool:
    if (
        await app.DATABASE.browser_sessions.get_browser_profile(
            profile_id=browser_profile_id, organization_id=organization_id
        )
        is None
    ):
        return False
    hidden = await app.AGENT_FUNCTION.hidden_browser_profile_ids(
        get_request_principal(), organization_id, {browser_profile_id}
    )
    return browser_profile_id not in hidden


async def clear_unknown_references(
    request: WorkflowCreateYAMLRequest, organization_id: str
) -> tuple[WorkflowCreateYAMLRequest, list[CodeBlockWarning]]:
    """For a new workflow: a copy of the request with unknown ids cleared, and one notice per cleared id."""
    unknown_targets = await _unknown_trigger_target_ids(
        _trigger_target_ids(request.workflow_definition.blocks), organization_id
    )
    browser_profile_id = _literal_id(request.browser_profile_id)
    clear_profile = browser_profile_id is not None and not await _browser_profile_is_known(
        browser_profile_id, organization_id
    )
    if not unknown_targets and not clear_profile:
        return request, []

    cleared = request.model_copy(deep=True)
    warnings: list[CodeBlockWarning] = []
    for path, block in _trigger_blocks(cleared.workflow_definition.blocks):
        if _literal_id(getattr(block, _TRIGGER_TARGET_FIELD, None)) in unknown_targets:
            setattr(block, _TRIGGER_TARGET_FIELD, "")
            label = getattr(block, "label", None)
            warnings.append(
                CodeBlockWarning(
                    block_label=label if isinstance(label, str) else None,
                    path=f"{path}.{_TRIGGER_TARGET_FIELD}",
                    code=REFERENCE_CLEARED_WARNING_CODE,
                    message="The workflow this block triggers was cleared because it is not a workflow in this "
                    "organization that you can access. Choose the workflow to trigger before running.",
                )
            )
    if clear_profile:
        cleared.browser_profile_id = None
        warnings.append(
            CodeBlockWarning(
                path=_BROWSER_PROFILE_FIELD,
                code=REFERENCE_CLEARED_WARNING_CODE,
                message="browser_profile_id was cleared because it is not a browser profile in this organization "
                "that you can access.",
            )
        )
    return cleared, warnings


async def reject_unknown_new_references(
    *,
    organization_id: str,
    blocks: object,
    previous_blocks: object,
    browser_profile_id: str | None = None,
    previous_browser_profile_id: str | None = None,
) -> None:
    """For an existing workflow: refuse a trigger target or browser profile id the previous version did not store."""
    stored_targets = _trigger_target_ids(previous_blocks)
    added: list[tuple[str | None, str]] = []
    for _, block in _trigger_blocks(blocks):
        value = _literal_id(getattr(block, _TRIGGER_TARGET_FIELD, None))
        if value is not None and value not in stored_targets:
            label = getattr(block, "label", None)
            added.append((label if isinstance(label, str) else None, value))
    unknown_targets = await _unknown_trigger_target_ids({value for _, value in added}, organization_id)
    for label, value in added:
        if value in unknown_targets:
            raise InvalidWorkflowReferenceId(_TRIGGER_TARGET_FIELD, value, "workflow", block_label=label)

    profile_id = _literal_id(browser_profile_id)
    if (
        profile_id is not None
        and profile_id != previous_browser_profile_id
        and not await _browser_profile_is_known(profile_id, organization_id)
    ):
        raise InvalidWorkflowReferenceId(_BROWSER_PROFILE_FIELD, profile_id, "browser profile")

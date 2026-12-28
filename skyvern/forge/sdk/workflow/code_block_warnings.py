"""Non-blocking notices about a workflow's code blocks, for the author who is about to save or has just saved them."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator

import structlog

from skyvern.forge.sdk.ember.code_block_preflight import scanner_advisory_diagnostics
from skyvern.forge.sdk.workflow.code_block_sensitive_code import sensitive_code_message
from skyvern.forge.sdk.workflow.models.workflow import CodeBlockWarning

LOG = structlog.get_logger()

SENSITIVE_CODE_WARNING_CODE = "sensitive_code"
SCANNER_ADVISORY_WARNING_CODE = "scanner_advisory"
# Bounds the concurrent scans one request can start; blocks past it get no notice.
MAX_WARNED_CODE_BLOCKS = 50
MAX_CODE_BLOCK_WARNINGS = 100


async def code_block_warnings(blocks: object, *, organization_id: str | None) -> list[CodeBlockWarning]:
    """`blocks` is a workflow definition's block list, as models or as their mappings. Never raises: a notice must
    not turn a valid draft or a stored save into an error."""
    try:
        return await _code_block_warnings(blocks, organization_id=organization_id)
    except Exception:
        LOG.warning("Failed to compute code block warnings", exc_info=True)
        return []


async def _code_block_warnings(blocks: object, *, organization_id: str | None) -> list[CodeBlockWarning]:
    found = list(_code_blocks(blocks, "workflow_definition.blocks"))[:MAX_WARNED_CODE_BLOCKS]
    diagnostics_by_block = await asyncio.gather(
        *(scanner_advisory_diagnostics(code, organization_id=organization_id) for _, _, code in found)
    )
    summaries: list[CodeBlockWarning] = []
    advisories: list[CodeBlockWarning] = []
    for (path, label, code), diagnostics in zip(found, diagnostics_by_block):
        if sensitive := sensitive_code_message(code):
            summaries.append(_warning(path, label, SENSITIVE_CODE_WARNING_CODE, sensitive))
        advisories.extend(_warning(path, label, SCANNER_ADVISORY_WARNING_CODE, d.message) for d in diagnostics)
    # Every block's summary is kept before any advisory, so one block's advisories cannot crowd out another's summary.
    kept = [*summaries, *advisories][:MAX_CODE_BLOCK_WARNINGS]
    block_order = {f"{path}.code": index for index, (path, _, _) in enumerate(found)}
    return sorted(kept, key=lambda warning: block_order[warning.path])


def _warning(path: str, label: str | None, code: str, message: str) -> CodeBlockWarning:
    return CodeBlockWarning(block_label=label, path=f"{path}.code", code=code, message=message)


def _code_blocks(blocks: object, path: str) -> Iterator[tuple[str, str | None, str]]:
    if not isinstance(blocks, list):
        return
    for index, block in enumerate(blocks):
        block_path = f"{path}[{index}]"
        code = _field(block, "code")
        if _field(block, "block_type") == "code" and isinstance(code, str) and code.strip():
            label = _field(block, "label")
            yield block_path, label if isinstance(label, str) else None, code
        yield from _code_blocks(_field(block, "loop_blocks"), f"{block_path}.loop_blocks")


def _field(block: object, name: str) -> object:
    return block.get(name) if isinstance(block, dict) else getattr(block, name, None)

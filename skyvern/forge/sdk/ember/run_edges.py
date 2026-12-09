from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from skyvern.forge.sdk.ember.block_type_aliases import normalize_ember_block_type_alias
from skyvern.forge.sdk.workflow.models.block import resolve_conditional_merge_edges


def normalized_block_type(block: Mapping[str, Any]) -> str:
    raw_type = block.get("block_type")
    return normalize_ember_block_type_alias(raw_type) if isinstance(raw_type, str) else ""


def run_successors(
    blocks: Sequence[Any], *, in_loop: bool = False, sequential: bool = False
) -> tuple[dict[str, set[str | None]], dict[str, str | None]]:
    """Where the run goes after each labelled block of one block list, and each conditional's own resolved next block.
    None means the run, or the loop body, ends there; ``sequential`` is a top-level list that runs in list order."""
    listed = [block for block in blocks if isinstance(block, Mapping) and isinstance(block.get("label"), str)]
    if sequential:
        following: list[str | None] = [block["label"] for block in listed[1:]]
        return {block["label"]: {target} for block, target in zip(listed, [*following, None])}, {}
    by_label: dict[str, Any] = {block["label"]: block for block in listed}
    conditionals = {label for label, block in by_label.items() if normalized_block_type(block) == "conditional"}
    default_next: dict[str, str | None] = {
        label: target if isinstance(target := block.get("next_block_label"), str) else None
        for label, block in by_label.items()
    }
    if not conditionals:
        for current, following_block in zip(listed, listed[1:]):
            default_next[current["label"]] = default_next[current["label"]] or following_block["label"]
    resolve_conditional_merge_edges(listed, by_label, default_next)

    successors: dict[str, set[str | None]] = {}
    for label, block in by_label.items():
        targets = (
            [
                branch.get("next_block_label") or (None if in_loop else default_next[label])
                for branch in block.get("branch_conditions") or []
                if isinstance(branch, Mapping)
            ]
            if label in conditionals
            else [default_next[label]]
        )
        successors[label] = {target if target in by_label else None for target in targets}
    return successors, {label: default_next[label] for label in conditionals}

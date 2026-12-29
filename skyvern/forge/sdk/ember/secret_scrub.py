"""Agent-context scrubbing of filled credential values from tool results, on the shared registry in
``skyvern.utils.secret_scrub``."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterator, Mapping
from functools import partial
from typing import TYPE_CHECKING, Any

import structlog

from skyvern.forge import app
from skyvern.forge.sdk.core.skyvern_context import GENERATED_PASSWORDS_KEY, recorded_new_account_passwords
from skyvern.forge.sdk.db.enums import WorkflowRunStatus
from skyvern.utils.secret_scrub import (
    REDACTED_SECRET_PLACEHOLDER,
    encoded_secret_variants,
    read_session_scrub_values,
    read_session_secret_field_values,
    register_session_scrub_values,
    register_session_secret_field_values,
)

if TYPE_CHECKING:
    from skyvern.forge.sdk.ember.runtime import AgentContext

LOG = structlog.get_logger()


def _session_id(ctx: AgentContext) -> str | None:
    session_id = getattr(ctx, "browser_session_id", None)
    return session_id if isinstance(session_id, str) and session_id else None


def register_secret_scrub_value(ctx: AgentContext, value: str | None) -> None:
    """Register a value and every encoded form of it, so a page that echoes the value URL- or
    HTML-encoded is scrubbed by the same exact-string pass."""
    if not isinstance(value, str) or not value:
        return
    values = getattr(ctx, "secret_scrub_values", None)
    variants = encoded_secret_variants(value)
    if isinstance(values, list):
        for variant in variants:
            if variant not in values:
                values.append(variant)
    register_session_scrub_values(_session_id(ctx), variants)


def register_secret_field_value(ctx: AgentContext, value: str | None, *, session_id: str | None = None) -> None:
    """Record a value that came from a secret credential field, so a save that newly writes it is refused."""
    if not isinstance(value, str) or not value:
        return
    variants = encoded_secret_variants(value)
    values = getattr(ctx, "secret_field_values", None)
    if isinstance(values, list):
        values.extend(variant for variant in variants if variant not in values)
    # Hidden there too, so a refusal or page read in a later chat on that session cannot show the value.
    for target in dict.fromkeys((_session_id(ctx), session_id)):
        register_session_secret_field_values(target, variants)
        register_session_scrub_values(target, variants)


def registered_secret_field_values(ctx: AgentContext) -> list[str]:
    values = getattr(ctx, "secret_field_values", None)
    merged = set(values) if isinstance(values, list) else set()
    session_id = _session_id(ctx)
    if session_id is not None:
        merged.update(read_session_secret_field_values(session_id))
    return sorted(merged, key=len, reverse=True)


def string_leaves(obj: Any) -> Iterator[str]:
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, Mapping):
        for value in obj.values():
            yield from string_leaves(value)
    elif isinstance(obj, (list, tuple, set, frozenset)):
        for value in obj:
            yield from string_leaves(value)


def register_secret_scrub_values_from_structure(ctx: AgentContext, obj: Any) -> None:
    """Register string leaves without treating field names as secret values."""
    for value in string_leaves(obj):
        register_secret_scrub_value(ctx, value)


def matching_origin_run_redaction_parameters(ctx: AgentContext, run_id: str | None = None) -> dict[str, Any] | None:
    """Return a mutable copy of the complete, run-bound model-disclosure scrub set."""
    registry = getattr(ctx, "origin_run_redaction_registry", None)
    if registry is None:
        return None
    # After an edit only the `last_run` browser's run still names the run whose values that page can show.
    expected_run_ids: set[str | None] = (
        {run_id} if run_id else {ctx.last_run_blocks_workflow_run_id, ctx.last_run_browser_workflow_run_id}
    )
    if (
        not registry.workflow_run_id
        or registry.workflow_run_id not in expected_run_ids
        or not registry.contains_sensitive_values
        or not registry.contains_all_sensitive_values
    ):
        return None

    def mutable(value: Any) -> Any:
        if isinstance(value, Mapping):
            return {key: mutable(item) for key, item in value.items()}
        if isinstance(value, (list, tuple, set, frozenset)):
            return [mutable(item) for item in value]
        return value

    return mutable(registry.parameters)


def registered_scrub_values(ctx: AgentContext) -> list[str]:
    """This turn's and this session's registered values, longest first."""
    return _registered_scrub_values(ctx)


def _registered_scrub_values(ctx: AgentContext) -> list[str]:
    merged: list[str] = []
    values = getattr(ctx, "secret_scrub_values", None)
    if isinstance(values, list):
        merged.extend(value for value in values if isinstance(value, str) and value)
    session_id = _session_id(ctx)
    if session_id is not None:
        merged.extend(read_session_scrub_values(session_id))
    # Longest first so an overlapping shorter value never splits a longer one.
    return sorted(set(merged), key=len, reverse=True)


def scrub_secrets_from_text(ctx: AgentContext, text: str) -> str:
    for value in _registered_scrub_values(ctx):
        text = text.replace(value, REDACTED_SECRET_PLACEHOLDER)
    return text


def is_registered_scrub_value(ctx: AgentContext, value: object) -> bool:
    """True when this exact string is one of the values registered for scrubbing.

    A caller that preserves a machine token across a scrub asks this first: the token itself may be
    the secret, and writing it back would undo the scrub for the one value that needed it.
    """
    return isinstance(value, str) and value in _registered_scrub_values(ctx)


def register_recorded_new_account_passwords(ctx: AgentContext, outputs: Any) -> frozenset[str]:
    """Hide the passwords v3 made that ``outputs`` record, also if this chat or process never got the run's handoff."""
    passwords = recorded_new_account_passwords(outputs)
    for password in passwords:
        register_secret_scrub_value(ctx, password)
    return passwords


async def register_saved_new_account_passwords(
    ctx: AgentContext, session_id: str | None, workflow_run_id: str, read: defaultdict[str, set[str]] | None = None
) -> bool:
    """Hide the passwords that a run on this browser, and the runs it started, have saved so far: v3 saves a password
    before it types it, so a page shows no other. True once all these runs have completed. ``read`` keeps the outputs
    that were read, by run, so the next call with it reads only what was written since."""
    read = defaultdict(set) if read is None else read
    all_completed = True
    run = await app.DATABASE.workflow_runs.get_workflow_run(workflow_run_id, organization_id=ctx.organization_id)
    pending = [run] if run else []
    while pending:
        run = pending.pop()
        # Its status was read before its outputs, so a run that had completed then has saved all that it made. A failed
        # run is final too, but it can go on with its any-outcome block.
        all_completed = all_completed and run.status == WorkflowRunStatus.completed
        outputs = await app.DATABASE.workflow_runs.get_workflow_run_outputs_holding(
            run.workflow_run_id, GENERATED_PASSWORDS_KEY, read[run.workflow_run_id]
        )
        if register_recorded_new_account_passwords(ctx, list(outputs.values())) and session_id:
            ctx.secret_run_browser_session_ids.add(session_id)
        read[run.workflow_run_id].update(outputs)
        pending += await app.DATABASE.workflow_runs.get_workflow_runs_by_parent_workflow_run_id(
            run.workflow_run_id, organization_id=ctx.organization_id
        )
    return all_completed


async def _settle_new_account_passwords(
    ctx: AgentContext, session_id: str, workflow_run_id: str, read: defaultdict[str, set[str]]
) -> bool:
    if await register_saved_new_account_passwords(ctx, session_id, workflow_run_id, read):
        ctx.awaited_run_secret_handoffs.pop((session_id, workflow_run_id), None)
    return True


def hide_new_account_passwords_before_browser_calls(ctx: AgentContext, session_id: str, workflow_run_id: str) -> None:
    """Until the run and those it started have completed, a tool call on its browser first hides what they saved."""
    ctx.awaited_run_secret_handoffs[(session_id, workflow_run_id)] = partial(
        _settle_new_account_passwords, ctx, session_id, workflow_run_id, defaultdict(set)
    )


def scrub_secrets_from_structure(ctx: AgentContext, obj: Any) -> Any:
    register_recorded_new_account_passwords(ctx, obj)
    return _scrub_structure(_registered_scrub_values(ctx), obj)


def _scrub_structure(values: list[str], obj: Any) -> Any:
    # Lazy: output_utils costs ~7.7s to import, which callers that only register or read values should not pay.
    from skyvern.forge.sdk.ember.output_utils import is_valid_image_base64  # noqa: PLC0415

    if not values:
        return obj
    replacements = 0

    def walk(node: Any) -> Any:
        nonlocal replacements
        if isinstance(node, str):
            # A short alphanumeric secret (an OTP code) can occur inside image
            # base64 by coincidence; replacing it would corrupt the image.
            if is_valid_image_base64(node):
                return node
            for value in values:
                if value in node:
                    replacements += node.count(value)
                    node = node.replace(value, REDACTED_SECRET_PLACEHOLDER)
            return node
        if isinstance(node, dict):
            return {walk(key): walk(item) for key, item in node.items()}
        if isinstance(node, list):
            return [walk(item) for item in node]
        if isinstance(node, tuple):
            return tuple(walk(item) for item in node)
        return node

    scrubbed = walk(obj)
    if replacements:
        LOG.info("Scrubbed registered secret values from a tool result", replacements=replacements)
    return scrubbed

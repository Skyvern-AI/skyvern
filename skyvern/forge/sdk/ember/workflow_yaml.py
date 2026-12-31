"""Copilot workflow-YAML normalization, chain repair, and Workflow conversion."""

from collections import Counter
from collections.abc import Collection, Iterable, Mapping, Sequence
from contextlib import suppress
from copy import deepcopy
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Any, Literal, TypeAlias, TypeGuard
from uuid import uuid4

import structlog
import yaml
from pydantic import ValidationError
from yaml.nodes import MappingNode, Node, ScalarNode, SequenceNode

from skyvern.constants import DEFAULT_LOGIN_PROMPT, DEFAULT_WORKFLOW_TITLES
from skyvern.exceptions import WorkflowNotFound
from skyvern.forge import app
from skyvern.forge.sdk.ember.block_type_aliases import normalize_ember_block_type_alias
from skyvern.forge.sdk.ember.output_contracts import declared_workflow_parameter_keys
from skyvern.forge.sdk.ember.workflow_block_traversal import (
    WorkflowBlockLocation,
    WorkflowBlockNodeLocation,
    workflow_block_locations,
    workflow_block_node_locations,
    workflow_link_node_mappings,
)
from skyvern.forge.sdk.workflow.authoring_yaml import authoring_yaml_workflow_definition, runs_in_list_order
from skyvern.forge.sdk.workflow.code_block_steps import (
    bind_referenced_parameters_in_yaml,
    derive_code_block_steps_in_yaml,
    is_code_block_type,
)
from skyvern.forge.sdk.workflow.exceptions import InvalidWorkflowDefinition
from skyvern.forge.sdk.workflow.models.block import build_workflow_graph, strip_finally_block_references
from skyvern.forge.sdk.workflow.models.parameter import (
    ParameterType,
    WorkflowParameterSensitivity,
    WorkflowParameterType,
)
from skyvern.forge.sdk.workflow.models.workflow import Workflow, WorkflowDefinition
from skyvern.forge.sdk.workflow.private_settings import (
    PRIVATE_WORKFLOW_SETTINGS_FIELDS,
    merge_extra_http_headers,
    resolve_cdp_connect_headers,
    resolve_proxy_location,
    resolve_totp_identifier,
    resolve_totp_verification_url,
    resolve_webhook_callback_url,
)
from skyvern.forge.sdk.workflow.runtime_completion import (
    CompletionCriterion,
    carried_contract,
    parse_completion_contract,
)
from skyvern.forge.sdk.workflow.secret_encryption import (
    definition_has_inline_secret_fields,
    preserve_workflow_definition_secrets,
)
from skyvern.forge.sdk.workflow.workflow_definition_converter import convert_workflow_definition
from skyvern.schemas.runs import ProxyLocation, RunEngine
from skyvern.schemas.workflows import (
    BlockType,
    BlockYAML,
    BranchConditionYAML,
    ConditionalBlockYAML,
    FileUploadBlockYAML,
    ForLoopBlockYAML,
    LoginBlockYAML,
    WhileLoopBlockYAML,
    WorkflowCreateYAMLRequest,
    WorkflowDefinitionYAML,
    WorkflowParameterYAML,
)
from skyvern.utils.secret_headers import SECRET_HEADER_MASK, merge_masked_headers
from skyvern.utils.secret_scrub import MIN_PERSISTED_REDACTION_LENGTH
from skyvern.utils.yaml_loader import (
    _YAML_NO_FOLD_WIDTH,
    compose_no_dates,
    dump_escaped_yaml,
    dump_workflow_yaml,
    safe_load_no_dates,
    scan_tokens,
)

LOG = structlog.get_logger()

_WORKFLOW_SETTINGS_WITH_RESOLVERS = (
    *PRIVATE_WORKFLOW_SETTINGS_FIELDS,
    "enable_self_healing",
    "mask_secrets",
    "pin_saved_session_ip",
)
# _process_workflow_yaml inherits these on an explicit null too; the other settings inherit only when omitted.
_SETTINGS_NULL_INHERITS = frozenset({"enable_self_healing", "mask_secrets", "pin_saved_session_ip"})
_WORKFLOW_SETTINGS_FIELDS = tuple(
    field_name
    for field_name in WorkflowCreateYAMLRequest.model_fields
    if field_name in Workflow.model_fields
    and field_name not in {"title", "workflow_definition", "folder_id", *_WORKFLOW_SETTINGS_WITH_RESOLVERS}
)
INHERITED_WORKFLOW_SETTINGS_FIELDS = {*_WORKFLOW_SETTINGS_FIELDS, *_SETTINGS_NULL_INHERITS}


def workflow_setting_inherits(request: WorkflowCreateYAMLRequest, key: str) -> bool:
    """Whether the save path takes setting ``key`` from the saved workflow instead of the request."""
    return key not in request.model_fields_set or (
        key in _SETTINGS_NULL_INHERITS and request.model_dump(include={key}).get(key) is None
    )


def inherited_workflow_settings(workflow: Workflow) -> dict[str, object]:
    """The non-private root settings a saved draft takes from ``workflow`` where it omits them."""
    settings = workflow.model_dump(include=INHERITED_WORKFLOW_SETTINGS_FIELDS)
    # Stored workflows allow legacy nulls; YAML requests require a boolean.
    settings["run_sequentially"] = settings["run_sequentially"] or False
    return settings


def inherited_header_settings(workflow: Workflow) -> dict[str, Any]:
    return {
        "extra_http_headers": workflow.extra_http_headers,
        "cdp_connect_headers": workflow.cdp_connect_headers,
    }


def merge_private_workflow_settings(
    *sources: dict[str, Any], inherited_settings: dict[str, Any] | None = None
) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    for source in sources:
        for key, value in source.items():
            if key not in PRIVATE_WORKFLOW_SETTINGS_FIELDS:
                continue
            if key in ("extra_http_headers", "cdp_connect_headers") and value is not None:
                if not isinstance(value, Mapping) or not all(
                    isinstance(name, str) and isinstance(header_value, str) for name, header_value in value.items()
                ):
                    continue
                resolved_headers = merge_masked_headers(
                    dict(value),
                    {**((inherited_settings or {}).get(key) or {}), **(merged.get(key) or {})},
                )
                value = resolved_headers
            merged[key] = value
    return merged


def submitted_private_workflow_settings(*sources: dict[str, Any]) -> dict[str, Any]:
    return deepcopy(
        {key: value for source in sources for key, value in source.items() if key in PRIVATE_WORKFLOW_SETTINGS_FIELDS}
    )


def private_workflow_settings_from_yaml(workflow_yaml: str | None) -> dict[str, Any]:
    if not workflow_yaml:
        return {}
    try:
        data = safe_load_no_dates(workflow_yaml)
    except Exception:  # noqa: BLE001 - Match the stripping seam's YAML constructor handling.
        return {}
    if not isinstance(data, dict):
        return {}
    settings = {key: data[key] for key in PRIVATE_WORKFLOW_SETTINGS_FIELDS if key in data}
    _canonicalize_ember_proxy_location(settings)
    return settings


def with_private_workflow_settings(
    request: WorkflowCreateYAMLRequest, private_settings: dict[str, Any]
) -> WorkflowCreateYAMLRequest:
    private_settings = merge_private_workflow_settings(private_settings)
    root_settings = {key: value for key, value in private_settings.items() if key not in request.model_fields_set}
    if "extra_http_headers" in private_settings:
        root_settings["extra_http_headers"] = merge_extra_http_headers(request, private_settings["extra_http_headers"])
    if "cdp_connect_headers" in private_settings:
        root_settings["cdp_connect_headers"] = resolve_cdp_connect_headers(
            request, private_settings["cdp_connect_headers"]
        )
    if not root_settings:
        return request
    # Revalidating the repaired block graph can reject legacy v1 workflows.
    data = {**root_settings, "title": request.title, "workflow_definition": {"parameters": [], "blocks": []}}
    _canonicalize_ember_proxy_location(data)
    try:
        validated = WorkflowCreateYAMLRequest.model_validate(data)
    except ValidationError as exc:
        fields = sorted(
            {
                str(error["loc"][0])
                for error in exc.errors(include_input=False, include_context=False, include_url=False)
                if error["loc"] and error["loc"][0] in root_settings
            }
        )
        raise yaml.YAMLError(f"Invalid private workflow settings ({', '.join(fields)}): ValidationError") from None
    return request.model_copy(
        update={key: getattr(validated, key) for key in root_settings if key in validated.model_fields_set}
    )


def runner_code_block_associations(
    workflow_yaml: str,
    *,
    prior_associations: dict[str, str] | None = None,
    preserve_existing: bool = False,
) -> dict[str, str]:
    """Assign opaque server-owned identities to code blocks without changing model-owned YAML.

    A server-composed block edit can explicitly retain a label's prior identity. A complete model
    replacement always receives fresh identities, even if it reproduces a prior label or source.
    """
    try:
        parsed = safe_load_no_dates(workflow_yaml)
    except yaml.YAMLError:
        return {}
    if not isinstance(parsed, dict):
        return {}
    associations: dict[str, str] = {}
    prior_associations = prior_associations or {}
    for location in workflow_block_locations(parsed):
        block = location.block
        label = block.get("label")
        if is_code_block_type(block.get("block_type")) and isinstance(label, str) and label:
            associations[label] = (
                prior_associations[label] if preserve_existing and label in prior_associations else f"cba_{uuid4().hex}"
            )
    return associations


def _parsed_workflow_definition(workflow_yaml: str | None) -> tuple[dict[str, Any], dict[str, Any]]:
    """The YAML document and its definition; both are empty when the text has no definition."""
    try:
        parsed = safe_load_no_dates(workflow_yaml or "")
    except Exception:
        return {}, {}
    definition = parsed.get("workflow_definition") if isinstance(parsed, dict) else None
    return (parsed, definition) if isinstance(definition, dict) else ({}, {})


def promises_by_file(contract: object) -> dict[tuple[str, str], CompletionCriterion]:
    """A contract's promises by id and kind. Another ``min_count`` is another demand for the same file."""
    return {(item.id, item.kind): item for item in parse_completion_contract({"completion_contract": contract})}


def reconcile_workflow_completion_contract(
    workflow_yaml: str,
    contract: dict[str, object] | None,
    *,
    previous_contract: dict[str, object] | None = None,
    prior_yaml: str | None = None,
    saved: Workflow | None = None,
) -> str:
    """Write the promises of a model-derived runtime contract, or their authoritative deletion, into the draft.

    The contract comes from validated model-authored tool metadata. Parsing here interprets only
    machine-generated YAML structure; it does not classify user prose or generated code. The contract
    replaces the promises of ``previous_contract``. Every other promise stays, so an unrelated contract is
    never mistaken for metadata this seam owns. A deletion is an explicit null. A text without the key
    takes over the entry of ``prior_yaml``, the draft before it, or, once there is a promise to write, the
    contract of ``saved``; see ``effective_completion_contract`` for a draft that has none.
    """
    parsed, definition = _parsed_workflow_definition(workflow_yaml)
    if not definition:
        return workflow_yaml
    updated = dict(definition)
    if "completion_contract" not in updated:
        _, prior_definition = _parsed_workflow_definition(prior_yaml)
        if "completion_contract" in prior_definition:
            updated["completion_contract"] = prior_definition["completion_contract"]
    if contract is not None or previous_contract is not None:
        inherited = carried_contract(saved.workflow_definition) if saved is not None else None
        stated = promises_by_file(updated.get("completion_contract", inherited))
        declared, outdated = promises_by_file(contract), promises_by_file(previous_contract)
        left = {file: item for file, item in stated.items() if file in declared or file not in outdated}
        if left := declared | left:
            updated["completion_contract"] = {"schema_version": 1, "criteria": [asdict(item) for item in left.values()]}
        elif stated:
            updated["completion_contract"] = None
    if updated == definition:
        return workflow_yaml
    return dump_workflow_yaml({**parsed, "workflow_definition": updated})


def stated_promises(workflow_yaml: str | None) -> dict[tuple[str, str], CompletionCriterion] | None:
    """What the text's own contract entry promises, nothing for null; None when the text has no entry."""
    _, definition = _parsed_workflow_definition(workflow_yaml)
    return promises_by_file(definition["completion_contract"]) if "completion_contract" in definition else None


def effective_completion_contract(workflow_yaml: str | None, saved: Workflow | None) -> dict[str, Any] | None:
    """The contract that accepting a draft leaves on the agent: the draft's own entry, also when it is
    null, or the saved agent's contract when the draft has no entry."""
    _, definition = _parsed_workflow_definition(workflow_yaml)
    if "completion_contract" in definition:
        return definition["completion_contract"]
    return carried_contract(saved.workflow_definition) if saved is not None else None


def _proxy_location_alias_key(value: str) -> str:
    return "_".join(value.strip().upper().replace("-", "_").split())


def _build_ember_proxy_location_aliases() -> dict[str, str]:
    aliases: dict[str, str] = {}

    def add(alias: str, proxy_location: ProxyLocation) -> None:
        aliases[_proxy_location_alias_key(alias)] = proxy_location.value

    for proxy_location in ProxyLocation:
        add(proxy_location.name, proxy_location)
        add(proxy_location.value, proxy_location)

    for proxy_location in ProxyLocation.residential_country_locations():
        add(ProxyLocation.get_country_code(proxy_location), proxy_location)

    add("USA", ProxyLocation.RESIDENTIAL)
    add("United States", ProxyLocation.RESIDENTIAL)
    add("United States of America", ProxyLocation.RESIDENTIAL)
    add("RESIDENTIAL_US", ProxyLocation.RESIDENTIAL)
    add("UK", ProxyLocation.RESIDENTIAL_GB)
    add("United Kingdom", ProxyLocation.RESIDENTIAL_GB)

    return aliases


_EMBER_PROXY_LOCATION_ALIASES = _build_ember_proxy_location_aliases()


def _canonicalize_ember_proxy_location(parsed_yaml: dict[str, Any]) -> None:
    if "proxy_location" not in parsed_yaml:
        return

    proxy_location = parsed_yaml.get("proxy_location")
    if not isinstance(proxy_location, str):
        return

    canonical = _EMBER_PROXY_LOCATION_ALIASES.get(_proxy_location_alias_key(proxy_location))
    if canonical is None:
        return

    parsed_yaml["proxy_location"] = canonical


def _canonicalize_ember_block_type_aliases(value: Any) -> None:
    if isinstance(value, dict):
        block_type = value.get("block_type")
        if isinstance(block_type, str):
            value["block_type"] = normalize_ember_block_type_alias(block_type)
        for child in value.values():
            _canonicalize_ember_block_type_aliases(child)
    elif isinstance(value, list):
        for item in value:
            _canonicalize_ember_block_type_aliases(item)


def _collect_reachable(
    start_label: str | None,
    label_to_block: dict[str, BlockYAML],
    reachable: set[str],
) -> None:
    pending = [start_label]
    while pending:
        current = pending.pop()
        if not current or current not in label_to_block or current in reachable:
            continue
        reachable.add(current)
        block = label_to_block[current]
        if isinstance(block, ConditionalBlockYAML):
            pending.extend(branch.next_block_label for branch in block.branch_conditions)
        pending.append(block.next_block_label)


def _break_cycles(
    start_label: str,
    label_to_block: dict[str, BlockYAML],
) -> bool:
    """Cut the first next_block_label edge that points back to a block already on the chain."""
    visited: set[str] = set()
    current: str | None = start_label
    while current and current in label_to_block:
        visited.add(current)
        block = label_to_block[current]
        target = block.next_block_label
        if target in visited:
            LOG.warning("Ember produced circular block chain, breaking cycle", cycle_target=target, broken_at=current)
            block.next_block_label = None
            return True
        current = target
    return False


def _find_terminal_label(
    start_label: str,
    label_to_block: dict[str, BlockYAML],
    all_labels: set[str],
) -> str | None:
    """Find the terminal block by walking the main chain from start_label."""
    visited: set[str] = set()
    current: str | None = start_label
    while current and current in label_to_block and current not in visited:
        visited.add(current)
        block = label_to_block[current]
        if block.next_block_label is None or block.next_block_label not in all_labels:
            return current
        current = block.next_block_label
    return None


def _order_orphaned_blocks(
    orphaned_labels: set[str],
    label_to_block: dict[str, BlockYAML],
    all_labels: set[str],
    blocks: list[BlockYAML],
) -> list[str]:
    """Order orphaned blocks by following their internal next_block_label chains.

    Multiple disconnected orphan sub-chains are concatenated in the order their
    chain-start appears in the original blocks list.
    """
    pointed_to: set[str] = set()
    for label in orphaned_labels:
        block = label_to_block[label]
        if block.next_block_label and block.next_block_label in orphaned_labels:
            pointed_to.add(block.next_block_label)

    # Chain starts are orphans not pointed to by another orphan.
    # Preserve original array order for deterministic stitching.
    chain_starts = [b.label for b in blocks if b.label in orphaned_labels and b.label not in pointed_to]

    # If all orphans point to each other (cycle), pick the first in array order.
    if not chain_starts:
        chain_starts = [next(b.label for b in blocks if b.label in orphaned_labels)]

    ordered: list[str] = []
    visited: set[str] = set()
    for start in chain_starts:
        current: str | None = start
        while current and current in orphaned_labels and current not in visited:
            visited.add(current)
            ordered.append(current)
            current = label_to_block[current].next_block_label

    # Append any remaining orphans not reached (multiple cycles).
    for block in blocks:
        if block.label in orphaned_labels and block.label not in visited:
            ordered.append(block.label)

    # Re-link the orphan chain so it forms a single connected path.
    # This may overwrite an orphan's original next_block_label that pointed to a
    # reachable block (a merge/join pattern).  Log when this happens.
    for i in range(len(ordered) - 1):
        old_target = label_to_block[ordered[i]].next_block_label
        new_target = ordered[i + 1]
        if old_target and old_target != new_target and old_target not in orphaned_labels:
            LOG.info(
                "Orphan re-link overwrites cross-chain reference",
                block=ordered[i],
                old_target=old_target,
                new_target=new_target,
            )
        label_to_block[ordered[i]].next_block_label = new_target
    if ordered:
        old_last_target = label_to_block[ordered[-1]].next_block_label
        if old_last_target and old_last_target not in orphaned_labels:
            LOG.info(
                "Orphan chain terminal overwrites cross-chain reference",
                block=ordered[-1],
                old_target=old_last_target,
            )
        label_to_block[ordered[-1]].next_block_label = None

    return ordered


def _chain_start_label(blocks: list[BlockYAML], label_to_block: dict[str, BlockYAML]) -> str:
    """The first block listed, unless the list as written is one graph from another block nothing points to."""
    targets: set[str | None] = set()
    for block in blocks:
        targets.add(block.next_block_label)
        if isinstance(block, ConditionalBlockYAML):
            targets.update(branch.next_block_label for branch in block.branch_conditions)
    roots = [block.label for block in blocks if block.label not in targets]
    if len(roots) == 1:
        reachable: set[str] = set()
        _collect_reachable(roots[0], label_to_block, reachable)
        if reachable == set(label_to_block):
            return roots[0]
    return blocks[0].label


def _drop_unknown_next_block_labels(blocks: list[BlockYAML]) -> list[tuple[BlockYAML, int | None, str]]:
    labels = {block.label for block in blocks}
    dropped: list[tuple[BlockYAML, int | None, str]] = []
    for block in blocks:
        if block.next_block_label is not None and block.next_block_label not in labels:
            dropped.append((block, None, block.next_block_label))
            block.next_block_label = None
        if isinstance(block, ConditionalBlockYAML):
            for index, branch in enumerate(block.branch_conditions):
                if branch.next_block_label is not None and branch.next_block_label not in labels:
                    # An empty text means that no step follows, so there is no link to replace.
                    if branch.next_block_label:
                        dropped.append((block, index, branch.next_block_label))
                    branch.next_block_label = None
    for block, branch_index, target in dropped:
        LOG.warning("Ember dropped link to unknown block", block=block.label, target=target, branch_index=branch_index)
    return dropped


def _save_takes_links(blocks: Sequence[BlockYAML], finally_block_label: str | None, loop_label: str | None) -> bool:
    if finally_block_label:
        blocks = strip_finally_block_references(blocks, finally_block_label)
    try:
        if blocks:
            build_workflow_graph(blocks, skip_sequential_defaulting=True, loop_label=loop_label)
    except InvalidWorkflowDefinition:
        return False
    return True


def _link_dropped_branches(dropped: Sequence[tuple[BlockYAML, int | None, str]]) -> None:
    for block, index, _ in dropped:
        if index is not None:
            assert isinstance(block, ConditionalBlockYAML)
            # A missing branch edge can leave the conditional's merge block unreachable.
            block.branch_conditions[index].next_block_label = block.next_block_label


def _repair_next_block_label_chain(
    blocks: list[BlockYAML],
    *,
    list_ordered: bool = False,
    finally_block_label: str | None = None,
    loop_label: str | None = None,
) -> list[dict[str, Any]]:
    """Null links to labels missing from the same list, then stitch blocks whose links the save refuses into one acyclic
    chain in place, recursing into loops. Links the save takes, or that stitching cannot mend, stay as written. A
    list_ordered (version 1) top level runs in list order and may not route, so only its loop bodies are stitched, by
    the rules of version 2. Returns each dropped link with the label it points to now."""
    conditionals = [block for block in blocks if isinstance(block, ConditionalBlockYAML)]
    written: list[tuple[BlockYAML | BranchConditionYAML, str | None]] = [
        *((block, block.next_block_label) for block in blocks if block.label != finally_block_label),
        *((branch, branch.next_block_label) for block in conditionals for branch in block.branch_conditions),
    ]
    dropped = _drop_unknown_next_block_labels(blocks)
    dropped_in_loops: list[dict[str, Any]] = []
    for block in blocks:
        if block.label == finally_block_label:
            # It runs after everything else, so its own link is never followed, and the save refuses one.
            block.next_block_label = None
        if isinstance(block, (ForLoopBlockYAML, WhileLoopBlockYAML)) and block.loop_blocks:
            dropped_in_loops += _repair_next_block_label_chain(block.loop_blocks, loop_label=block.label)
    _link_dropped_branches(dropped)
    if not list_ordered and not _save_takes_links(blocks, finally_block_label, loop_label):
        _stitch_next_block_label_chain([block for block in blocks if block.label != finally_block_label])
        _link_dropped_branches(dropped)
        for conditional in conditionals:
            if loop_label is None and not any(branch.next_block_label for branch in conditional.branch_conditions):
                # From an empty branch a run follows the conditional's own link, but the save does not count it. In a
                # loop's body an empty branch ends the round instead.
                for branch in conditional.branch_conditions:
                    branch.next_block_label = conditional.next_block_label
        if not _save_takes_links(blocks, finally_block_label, loop_label):
            # Put back, also a link to a missing step, so that the save's error names what the model wrote.
            for holder, target in written:
                holder.next_block_label = target
            dropped = []

    links: list[dict[str, Any]] = []
    for block, index, target in dropped:
        if index is None:
            now = block.next_block_label
        else:
            assert isinstance(block, ConditionalBlockYAML)
            now = block.branch_conditions[index].next_block_label
        links.append({"block": block.label, "branch_index": index, "target": target, "now": now})
    return links + dropped_in_loops


def _stitch_next_block_label_chain(blocks: list[BlockYAML]) -> None:
    if len(blocks) <= 1:
        return

    # Warn on duplicate labels — the dict comprehension silently keeps the last
    # occurrence, so earlier blocks with the same label become invisible.
    seen_labels: set[str] = set()
    for block in blocks:
        if block.label in seen_labels:
            LOG.warning("Ember produced duplicate block label", label=block.label)
        seen_labels.add(block.label)

    label_to_block: dict[str, BlockYAML] = {block.label: block for block in blocks}
    all_labels = set(label_to_block.keys())

    start_label = _chain_start_label(blocks, label_to_block)
    # Cycles among blocks unreachable from the start are handled by _order_orphaned_blocks's re-linking.
    _break_cycles(start_label, label_to_block)

    reachable: set[str] = set()
    _collect_reachable(start_label, label_to_block, reachable)

    # Branch targets are not in list order, so stitching them in list order chains one branch into the other.
    # They join the chain through their conditional once it is linked; its merge point is stitched like any block.
    branch_only: set[str] = set()
    for block in blocks:
        if isinstance(block, ConditionalBlockYAML):
            in_branches: set[str] = set()
            for branch in block.branch_conditions:
                _collect_reachable(branch.next_block_label, label_to_block, in_branches)
            after_merge: set[str] = set()
            _collect_reachable(block.next_block_label, label_to_block, after_merge)
            branch_only |= in_branches - after_merge

    orphaned_labels = all_labels - reachable - branch_only
    if orphaned_labels:
        LOG.warning(
            "Ember produced disconnected workflow blocks, repairing chain",
            orphaned_labels=sorted(orphaned_labels),
            reachable_labels=sorted(reachable),
        )

        terminal_label = _find_terminal_label(start_label, label_to_block, all_labels)
        ordered_orphan_labels = _order_orphaned_blocks(orphaned_labels, label_to_block, all_labels, blocks)

        if terminal_label and ordered_orphan_labels:
            label_to_block[terminal_label].next_block_label = ordered_orphan_labels[0]


def _normalize_ember_yaml(workflow_yaml: str) -> WorkflowCreateYAMLRequest:
    return _normalize_ember_yaml_with_dropped_links(workflow_yaml)[0]


def _normalize_ember_yaml_with_dropped_links(
    workflow_yaml: str,
) -> tuple[WorkflowCreateYAMLRequest, list[dict[str, Any]]]:
    parsed_yaml = safe_load_no_dates(workflow_yaml)

    # Fixing trivial common LLM mistakes; non-dict YAML falls through to model_validate.
    if isinstance(parsed_yaml, dict):
        # title is schema-required; coerce rather than force a self-healing round-trip.
        parsed_yaml.setdefault("title", "")
        _canonicalize_ember_proxy_location(parsed_yaml)
        workflow_definition = parsed_yaml.get("workflow_definition", None)
        if workflow_definition:
            _canonicalize_ember_block_type_aliases(workflow_definition)
            blocks = workflow_definition.get("blocks", []) or []
            for block in blocks:
                block["title"] = block.get("title", "")

    workflow_yaml_request = WorkflowCreateYAMLRequest.model_validate(parsed_yaml)
    list_ordered = runs_in_list_order(parsed_yaml["workflow_definition"])

    # Post-processing
    for block in workflow_yaml_request.workflow_definition.blocks:
        if isinstance(block, LoginBlockYAML) and not block.navigation_goal:
            block.navigation_goal = DEFAULT_LOGIN_PROMPT

    workflow_yaml_request.workflow_definition.parameters = [
        p for p in workflow_yaml_request.workflow_definition.parameters if p.parameter_type != ParameterType.OUTPUT
    ]

    dropped_links = _repair_next_block_label_chain(
        workflow_yaml_request.workflow_definition.blocks,
        list_ordered=list_ordered,
        finally_block_label=workflow_yaml_request.workflow_definition.finally_block_label,
    )

    return workflow_yaml_request, dropped_links


def _yaml_bool_setting(workflow_yaml: str | None, setting_name: str) -> bool | None:
    if not workflow_yaml:
        return None
    try:
        parsed = safe_load_no_dates(workflow_yaml)
    except yaml.YAMLError:
        return None
    if not isinstance(parsed, dict):
        return None
    value = parsed.get(setting_name)
    return value if isinstance(value, bool) else None


def _yaml_enable_self_healing(workflow_yaml: str | None) -> bool | None:
    return _yaml_bool_setting(workflow_yaml, "enable_self_healing")


def _yaml_pin_saved_session_ip(workflow_yaml: str | None) -> bool | None:
    return _yaml_bool_setting(workflow_yaml, "pin_saved_session_ip")


def _is_root_title_key(line: str) -> bool:
    """Whether ``line`` opens the document's own ``title`` key, quoted or not."""
    if not line or line[:1].isspace() or ":" not in line:
        return False
    return line.split(":", 1)[0].strip().strip("\"'") == "title"


def _verified_title_edit(original: str, edited: str, title: str) -> str:
    """Keep a line-level edit only when the parser agrees it set the root title.

    The scan reasons about lines while every consumer reasons about the parsed document;
    a shape that makes those disagree keeps the original rather than a broken draft.
    """
    try:
        if workflow_yaml_title(edited) == title:
            return edited
    except Exception:
        pass
    return original


def with_workflow_yaml_title(workflow_yaml: str | None, title: str) -> str:
    """Set ``title`` on a workflow YAML document, preserving the rest byte-for-byte.

    Line-level rather than a parse/dump round-trip, which would reflow the model's block
    scalars (code bodies, prompts) and churn every downstream diff.
    """
    # Sits on the proposal-persist path: a formatting concern must never cost the proposal.
    if not workflow_yaml or not isinstance(title, str) or not title.strip():
        return workflow_yaml or ""
    # Unbounded width: at PyYAML's default of 80 a long title folds onto a second line, and
    # a one-line replacement would leave the old continuation to be folded back into the new
    # scalar — which compounds on every accepted turn.
    serialized = yaml.safe_dump(
        {"title": title}, default_flow_style=False, allow_unicode=True, width=_YAML_NO_FOLD_WIDTH
    ).strip()
    lines = workflow_yaml.splitlines()
    trailing_newline = "\n" if workflow_yaml.endswith("\n") else ""
    for index, line in enumerate(lines):
        if not _is_root_title_key(line):
            continue
        # Drop the old value's continuation lines (a folded or block scalar), which would
        # otherwise dangle after the replacement and be absorbed into the new title. A blank
        # line inside a block scalar is part of it, so look past one for more indented text.
        end = index + 1
        while end < len(lines):
            if lines[end][:1].isspace() and lines[end].strip():
                end += 1
                continue
            following = next((offset for offset in range(end, len(lines)) if lines[offset].strip()), None)
            if not lines[end].strip() and following is not None and lines[following][:1].isspace():
                end = following + 1
                continue
            break
        lines[index:end] = [serialized]
        return _verified_title_edit(workflow_yaml, "\n".join(lines) + trailing_newline, title)
    # Prepending ahead of a leading ``---`` would make two documents, which safe_load rejects.
    insert_at = 1 if lines and lines[0].strip() == "---" else 0
    lines.insert(insert_at, serialized)
    return _verified_title_edit(workflow_yaml, "\n".join(lines) + trailing_newline, title)


def workflow_yaml_title(workflow_yaml: str | None) -> str | None:
    if not workflow_yaml:
        return None
    try:
        parsed = safe_load_no_dates(workflow_yaml)
    except yaml.YAMLError:
        return None
    if not isinstance(parsed, dict):
        return None
    title = parsed.get("title")
    return title.strip() if isinstance(title, str) and title.strip() else None


SecretFieldOwner: TypeAlias = tuple[Literal["workflow", "block", "parameter"], str]
SecretFieldLocation: TypeAlias = tuple[SecretFieldOwner, str]
# Text outside every scalar, such as a YAML comment or an anchor name, has no field.
UNPARSED_TEXT_LOCATION: SecretFieldLocation = (("workflow", "workflow"), "")


def _secret_field_owners(document: Node) -> dict[int, SecretFieldOwner]:
    # Only blocks the workflow runs and its declared inputs own fields; a block-shaped mapping elsewhere, such
    # as inside an http_request body, counts under the field that holds it.
    def text(node: Node | None, key: str) -> str:
        entry = _mapping_node_value(node, key)
        return entry[1].value if entry is not None and isinstance(entry[1], ScalarNode) else ""

    owners: dict[int, SecretFieldOwner] = {
        id(location.block): ("block", text(location.block, "label"))
        for location in workflow_block_node_locations(document)
    }
    definition = _mapping_node_value(document, "workflow_definition")
    parameters = _mapping_node_value(definition[1], "parameters") if definition is not None else None
    if parameters is not None and isinstance(parameters[1], SequenceNode):
        for parameter in parameters[1].value:
            owners[id(parameter)] = ("parameter", text(parameter, "key"))
    return owners


def _secret_field_counts(
    document: Node | None, recorded: Mapping[str, Collection[str]]
) -> Counter[tuple[SecretFieldLocation, str]]:
    counts: Counter[tuple[SecretFieldLocation, str]] = Counter()
    if document is None:
        return counts
    owners = _secret_field_owners(document)
    walking: set[int] = set()

    def walk(node: Node, location: SecretFieldLocation | None) -> None:
        # A recursive alias would never end; its text is counted where its anchor is.
        if id(node) in walking:
            return
        walking.add(id(node))
        if isinstance(node, MappingNode):
            owner = owners.get(id(node))
            for key, child in node.value:
                field_name = key.value if isinstance(key, ScalarNode) else "?"
                if owner is not None:
                    child_location: SecretFieldLocation | None = (owner, field_name)
                elif location is None:
                    child_location = (("workflow", "workflow"), field_name)
                else:
                    child_location = location
                walk(key, child_location)
                walk(child, child_location)
        elif isinstance(node, SequenceNode):
            for child in node.value:
                walk(child, location)
        elif isinstance(node, ScalarNode) and location is not None:
            for value, forms in recorded.items():
                if occurrences := sum(node.value.count(form) for form in forms):
                    counts[(location, value)] += occurrences
        walking.discard(id(node))

    walk(document, None)
    return counts


def _text_outside_scalars(text: str) -> str:
    # A scalar's spelling changes with its quoting, so a re-quoted value the bases hold must not count here.
    pieces, end = [], 0
    for token in scan_tokens(text):
        if isinstance(token, yaml.ScalarToken):
            start_mark, end_mark = token.start_mark, token.end_mark
            # The stubs type a token's marks as optional, but the scanner sets both on every token it yields.
            assert start_mark is not None and end_mark is not None
            start = start_mark.index
            if token.style in ("|", ">"):
                # A block scalar's header line can end in a comment, which is not part of the value.
                start = text.find("\n", start) + 1 or end_mark.index
            pieces.append(text[end:start])
            end = max(start, end_mark.index)
    pieces.append(text[end:])
    return "\n".join(pieces)


def new_secret_field_locations(
    candidate_yaml: str, base_yamls: Sequence[str | None], recorded: Collection[str]
) -> list[SecretFieldLocation]:
    """Each (owner, field) where the candidate holds a recorded string more times than any base does there, or
    ``UNPARSED_TEXT_LOCATION`` when only its text outside every scalar does. Composed nodes keep every scalar as
    text, a duplicate key's included."""
    values = {value for value in recorded if len(value) >= MIN_PERSISTED_REDACTION_LENGTH}
    if not values:
        return []
    # A folded or plain multi-line scalar composes a value's line breaks to spaces.
    forms = {value: {value, " ".join(value.splitlines())} for value in values}
    try:
        candidate = _secret_field_counts(compose_no_dates(candidate_yaml), forms)
    except yaml.YAMLError:
        return []
    bases: dict[str, Counter[tuple[SecretFieldLocation, str]]] = {}
    for base_yaml in base_yamls:
        if not base_yaml:
            LOG.info("ember secret-field check counts a missing base workflow as empty")
            continue
        if base_yaml in bases:
            continue
        try:
            bases[base_yaml] = _secret_field_counts(compose_no_dates(base_yaml), forms)
        except yaml.YAMLError:
            LOG.warning("ember secret-field check counts an unparseable base workflow as empty")
    locations = sorted(
        {
            location
            for (location, value), occurrences in candidate.items()
            if occurrences > max((base[(location, value)] for base in bases.values()), default=0)
        }
    )
    if locations:
        return locations
    # The text outside the scalars is pieces of the raw text joined by newlines, so only these values can occur there.
    possible = {value for value in values if all(line in candidate_yaml for line in value.split("\n"))}
    if not possible:
        return []
    try:
        candidate_outside = _text_outside_scalars(candidate_yaml)
    except yaml.YAMLError:
        # libyaml can compose text that PyYAML cannot scan.
        return [UNPARSED_TEXT_LOCATION]
    outside = {value: occurrences for value in possible if (occurrences := candidate_outside.count(value))}
    if not outside:
        return []
    base_outsides = []
    for base_yaml in bases:
        try:
            base_outsides.append(_text_outside_scalars(base_yaml))
        except yaml.YAMLError:
            LOG.warning("ember secret-field check counts an unparseable base workflow as empty")
    if any(
        occurrences > max((base_outside.count(value) for base_outside in base_outsides), default=0)
        for value, occurrences in outside.items()
    ):
        return [UNPARSED_TEXT_LOCATION]
    return []


def _ember_yaml_request(workflow_yaml: str, *, bind_parameters: bool = True) -> WorkflowCreateYAMLRequest:
    # Single seam every copilot YAML->Workflow conversion passes through, so code
    # blocks get their plain-view steps regardless of which path produced the YAML
    # (the update_workflow tool derives them upstream; the inline REPLACE_WORKFLOW
    # fallbacks would otherwise surface "No steps yet").
    workflow_yaml = derive_code_block_steps_in_yaml(workflow_yaml)
    # Same reasoning one field over: a block whose code names a declared parameter but omits it
    # from parameter_keys gets no value at runtime and dies on NameError mid-login.
    if bind_parameters:
        workflow_yaml = bind_referenced_parameters_in_yaml(workflow_yaml)
    return _normalize_ember_yaml(workflow_yaml)


def _ember_definition_from_yaml(
    workflow_yaml: str,
    workflow_id: str,
    *,
    bind_parameters: bool = True,
    previous_definition: WorkflowDefinition | None = None,
) -> tuple[WorkflowCreateYAMLRequest, WorkflowDefinition]:
    """``previous_definition`` supplies the sensitivity of every input the YAML lists without one."""
    workflow_yaml_request = _ember_yaml_request(workflow_yaml, bind_parameters=bind_parameters)
    return workflow_yaml_request, convert_workflow_definition(
        workflow_definition_yaml=workflow_yaml_request.workflow_definition,
        workflow_id=workflow_id,
        previous_definition=previous_definition,
    )


def omits_input_sensitivity(definition: WorkflowDefinitionYAML) -> bool:
    return any(
        isinstance(parameter, WorkflowParameterYAML) and parameter.sensitivity is None
        for parameter in definition.parameters
    )


def ember_round_trip_definition(definition: WorkflowDefinition, *, workflow_id: str) -> WorkflowDefinition:
    """The definition as Copilot's own save path would persist it, whoever authored it."""
    workflow_definition = authoring_yaml_workflow_definition(definition.model_dump(mode="json", exclude_none=True))
    # Legacy rows can carry version 1 beside stitched next_block_label routing, which validation rejects;
    # letting validation derive the version again round-trips them.
    workflow_definition.pop("version", None)
    # Not dump_workflow_yaml: its unescaped U+0085 reloads as a space, so two different blocks could compare equal.
    workflow_yaml = dump_escaped_yaml({"title": "", "workflow_definition": workflow_definition})
    return _ember_definition_from_yaml(workflow_yaml, workflow_id, previous_definition=definition)[1]


# The editor writes '' for every unset optional text field, and the upload block reads each one by truthiness or
# `or default`, so '' means unset there. Other blocks keep '': a task's blank url skips page inheritance.
_FILE_UPLOAD_BLANK_MEANS_UNSET = frozenset(
    name
    for name, field in FileUploadBlockYAML.model_fields.items()
    if field.annotation == (str | None) and field.default is None
)


def canonical_ember_workflow(
    workflow_yaml: str, inherited: Mapping[str, Any] | None = None, *, bind_parameters: bool = True
) -> dict[str, Any]:
    """The workflow as ``workflow_to_authoring_yaml`` would write it once saved, so two spellings of one workflow
    compare equal. A top-level setting the YAML omits takes its ``inherited`` value, as the save path does."""
    request, definition = _ember_definition_from_yaml(workflow_yaml, workflow_id="", bind_parameters=bind_parameters)
    data = request.model_dump(mode="json", exclude_none=True)
    data["workflow_definition"] = authoring_yaml_workflow_definition(
        definition.model_dump(mode="json", exclude_none=True)
    )
    canonical = WorkflowCreateYAMLRequest.model_validate(data).model_dump(mode="json", exclude_none=True)
    for location in workflow_block_locations(canonical):
        if location.block.get("block_type") == BlockType.FILE_UPLOAD.value:
            for key in _FILE_UPLOAD_BLANK_MEANS_UNSET & {k for k, v in location.block.items() if v == ""}:
                del location.block[key]
    for key, value in (inherited or {}).items():
        if key != "workflow_definition" and workflow_setting_inherits(request, key):
            canonical[key] = value
    return canonical


async def _process_workflow_yaml(
    workflow_id: str,
    workflow_permanent_id: str,
    organization_id: str,
    workflow_yaml: str,
    settings_fallback_yaml: str | None = None,
    settings_fallback_workflow: Workflow | None = None,
    private_workflow_settings: dict[str, Any] | None = None,
    prefer_live_title: bool = False,
    for_offer: bool = False,
) -> Workflow:
    """A draft that is about to be offered (for_offer) raises what the save would refuse."""
    workflow_yaml_request = _ember_yaml_request(workflow_yaml)

    enable_self_healing = workflow_yaml_request.enable_self_healing
    if enable_self_healing is None:
        # Copilot YAML routinely omits settings it didn't touch; omission must inherit —
        # the canonical-persist comparison would otherwise read the schema default as an
        # explicit disable. The submitted draft YAML wins over persisted state so an
        # unsaved editor toggle survives an unrelated copilot edit. A persisted-lookup
        # failure propagates: failing the save is safer than writing an implicit disable.
        enable_self_healing = _yaml_enable_self_healing(settings_fallback_yaml)

    mask_secrets = workflow_yaml_request.mask_secrets
    if mask_secrets is None:
        mask_secrets = _yaml_bool_setting(settings_fallback_yaml, "mask_secrets")

    pin_saved_session_ip = _yaml_pin_saved_session_ip(workflow_yaml)
    if pin_saved_session_ip is None:
        pin_saved_session_ip = _yaml_pin_saved_session_ip(settings_fallback_yaml)

    if enable_self_healing is None:
        fallback_value = getattr(settings_fallback_workflow, "enable_self_healing", None)
        enable_self_healing = fallback_value if isinstance(fallback_value, bool) else None
    if mask_secrets is None:
        fallback_value = getattr(settings_fallback_workflow, "mask_secrets", None)
        mask_secrets = fallback_value if isinstance(fallback_value, bool) else None
    if pin_saved_session_ip is None:
        fallback_value = getattr(settings_fallback_workflow, "pin_saved_session_ip", None)
        pin_saved_session_ip = fallback_value if isinstance(fallback_value, bool) else None

    saved_rows: list[Workflow | None] = []

    async def saved_workflow() -> Workflow | None:
        if not saved_rows:
            try:
                saved_rows.append(
                    await app.WORKFLOW_SERVICE.get_workflow_by_permanent_id(
                        workflow_permanent_id=workflow_permanent_id,
                        organization_id=organization_id,
                    )
                )
            except WorkflowNotFound:
                saved_rows.append(None)
        return saved_rows[0]

    previous_workflow = settings_fallback_workflow
    if previous_workflow is None and omits_input_sensitivity(workflow_yaml_request.workflow_definition):
        previous_workflow = await saved_workflow()
    updated_workflow_definition = convert_workflow_definition(
        workflow_definition_yaml=workflow_yaml_request.workflow_definition,
        workflow_id=workflow_id,
        previous_definition=previous_workflow.workflow_definition if previous_workflow is not None else None,
    )

    current_workflow = settings_fallback_workflow
    if definition_has_inline_secret_fields(workflow_yaml_request.workflow_definition):
        current_workflow = current_workflow or await saved_workflow()
        preserve_workflow_definition_secrets(
            updated_workflow_definition,
            current_workflow.workflow_definition if current_workflow is not None else None,
            workflow_yaml_request.workflow_definition,
        )
    if enable_self_healing is None or mask_secrets is None or pin_saved_session_ip is None:
        current_workflow = await saved_workflow()
    if enable_self_healing is None:
        enable_self_healing = bool(current_workflow and getattr(current_workflow, "enable_self_healing", False))
    if mask_secrets is None:
        mask_secrets = bool(current_workflow and getattr(current_workflow, "mask_secrets", False))
    if pin_saved_session_ip is None:
        pin_saved_session_ip = bool(current_workflow and getattr(current_workflow, "pin_saved_session_ip", False))

    # Omission-must-inherit, same as the settings above: the model re-emits whatever title it was
    # handed, so a draft still carrying the placeholder must not un-name an agent already named.
    title = workflow_yaml_request.title or ""
    if title in DEFAULT_WORKFLOW_TITLES or not title:
        # First candidate that is an actual name: the submitted draft may still carry the
        # placeholder while canonical holds a rename that landed mid-turn, and vice versa.
        candidates = (
            workflow_yaml_title(settings_fallback_yaml),
            settings_fallback_workflow.title if settings_fallback_workflow is not None else None,
        )
        for candidate in candidates:
            named = (candidate or "").strip()
            if named and named not in DEFAULT_WORKFLOW_TITLES:
                title = named
                break
    if not title or title in DEFAULT_WORKFLOW_TITLES or prefer_live_title:
        # A background rename writes only the row, so no in-memory candidate carries it. Callers set
        # prefer_live_title when their title cannot be a rename, letting a later rename reach the row.
        persisted = await saved_workflow()
        if persisted is not None and persisted.title and persisted.title not in DEFAULT_WORKFLOW_TITLES:
            title = persisted.title

    settings_source = settings_fallback_workflow or current_workflow
    if settings_source is None and (
        any(
            field_name not in workflow_yaml_request.model_fields_set
            for field_name in (*_WORKFLOW_SETTINGS_FIELDS, *_WORKFLOW_SETTINGS_WITH_RESOLVERS)
        )
        or any(
            SECRET_HEADER_MASK in (headers or {}).values()
            for headers in (workflow_yaml_request.extra_http_headers, workflow_yaml_request.cdp_connect_headers)
        )
    ):
        settings_source = await saved_workflow()
    if private_workflow_settings:
        private_settings = merge_private_workflow_settings(
            private_workflow_settings,
            inherited_settings=inherited_header_settings(settings_source) if settings_source is not None else None,
        )
        workflow_yaml_request = with_private_workflow_settings(workflow_yaml_request, private_settings)
    extra_http_headers = merge_extra_http_headers(
        workflow_yaml_request, settings_source.extra_http_headers if settings_source is not None else None
    )
    cdp_connect_headers = resolve_cdp_connect_headers(
        workflow_yaml_request, settings_source.cdp_connect_headers if settings_source is not None else None
    )
    workflow_settings = {
        field_name: getattr(settings_source, field_name)
        if field_name not in workflow_yaml_request.model_fields_set and settings_source is not None
        else getattr(workflow_yaml_request, field_name)
        for field_name in _WORKFLOW_SETTINGS_FIELDS
    }
    workflow_settings["persist_browser_session"] = workflow_settings["persist_browser_session"] or False
    # Stored workflows allow legacy nulls; YAML requests require a boolean.
    workflow_settings["run_sequentially"] = workflow_settings["run_sequentially"] or False

    now = datetime.now(timezone.utc)
    workflow = Workflow(
        workflow_id=workflow_id,
        organization_id=organization_id,
        title=title,
        workflow_permanent_id=workflow_permanent_id,
        version=1,
        workflow_definition=updated_workflow_definition,
        proxy_location=resolve_proxy_location(
            workflow_yaml_request, settings_source.proxy_location if settings_source is not None else None
        ),
        totp_verification_url=resolve_totp_verification_url(
            workflow_yaml_request, settings_source.totp_verification_url if settings_source is not None else None
        ),
        totp_identifier=resolve_totp_identifier(
            workflow_yaml_request, settings_source.totp_identifier if settings_source is not None else None
        ),
        webhook_callback_url=resolve_webhook_callback_url(
            workflow_yaml_request, settings_source.webhook_callback_url if settings_source is not None else None
        ),
        mask_secrets=mask_secrets,
        pin_saved_session_ip=pin_saved_session_ip,
        extra_http_headers=extra_http_headers,
        cdp_connect_headers=cdp_connect_headers,
        enable_self_healing=enable_self_healing,
        created_at=now,
        modified_at=now,
        **workflow_settings,
    )
    if for_offer:
        app.WORKFLOW_SERVICE.validate_definition_for_save(workflow, workflow.workflow_definition)
    return workflow


class BlockEditError(Exception):
    """A block-scoped edit that could not be applied as asked."""


def _mapping_node_value(node: Node | None, key: str) -> tuple[ScalarNode, Node] | None:
    if not isinstance(node, MappingNode):
        return None
    for key_node, value_node in node.value:
        if isinstance(key_node, ScalarNode) and key_node.value == key:
            return key_node, value_node
    return None


def _node_location_by_label(root: Node | None, label: str) -> WorkflowBlockNodeLocation:
    locations = workflow_block_node_locations(root)
    matches = [location for location in locations if _node_label(location.block) == label]
    if not matches:
        raise BlockEditError(f"No block labelled {label!r}.")
    if len(matches) > 1:
        paths = ", ".join(location.path for location in matches)
        raise BlockEditError(
            f"{len(matches)} blocks share the label {label!r}; labels must be unique to edit one. Paths: {paths}."
        )
    return matches[0]


def _node_label(block: MappingNode) -> str | None:
    label_pair = _mapping_node_value(block, "label")
    label_node = label_pair[1] if label_pair else None
    return label_node.value if isinstance(label_node, ScalarNode) else None


def _code_scalar_source(stored_yaml: str, label: str) -> tuple[Node, ScalarNode, int]:
    """Locate one existing block's code using PyYAML's parser-owned source marks."""
    root = compose_no_dates(stored_yaml)
    if root is None or not workflow_block_node_locations(root):
        raise BlockEditError("The stored workflow has no workflow_definition.blocks to edit.")
    location = _node_location_by_label(root, label)
    _require_unaliased_value(root, location.block)
    code_pair = _mapping_node_value(location.block, "code")
    if code_pair is None or not isinstance(code_pair[1], ScalarNode):
        raise BlockEditError(f"Block {label!r} has no code to edit.")
    return root, code_pair[1], int(code_pair[0].start_mark.column) + 2


def _node_reference_counts(root: Node) -> dict[int, int]:
    counts: dict[int, int] = {id(root): 1}
    stack = [root]
    expanded: set[int] = set()
    while stack:
        node = stack.pop()
        if id(node) in expanded:
            continue
        expanded.add(id(node))
        children = (
            [child for pair in node.value for child in pair]
            if isinstance(node, MappingNode)
            else list(node.value)
            if isinstance(node, SequenceNode)
            else []
        )
        for child in children:
            counts[id(child)] = counts.get(id(child), 0) + 1
            stack.append(child)
    return counts


def _require_unaliased_nodes(root: Node, nodes: Iterable[Node]) -> None:
    counts = _node_reference_counts(root)
    if any(counts.get(id(node), 0) > 1 for node in nodes):
        raise BlockEditError("This field is used by a YAML alias and cannot be edited without changing another field.")


def _require_unaliased_value(root: Node, value_node: Node) -> None:
    _require_unaliased_nodes(root, [value_node])


def _render_code_scalar(code: str, *, content_indent: int, source_style: str | None) -> str:
    """Serialize model-authored code as one YAML scalar without touching surrounding bytes."""
    if not code:
        return "''\n"
    if source_style not in {"|", ">"}:
        dumped = yaml.safe_dump(code, allow_unicode=True, default_flow_style=True, width=_YAML_NO_FOLD_WIDTH)
        if dumped.endswith("\n...\n"):
            return dumped[: -len("\n...\n")]
        return dumped.removesuffix("\n")

    trailing_newlines = len(code) - len(code.rstrip("\n"))
    chomp = "+" if trailing_newlines > 1 else "" if trailing_newlines == 1 else "-"
    first_nonempty = next((line for line in code.splitlines() if line), "")
    indentation_indicator = "2" if first_nonempty[:1].isspace() else ""
    indicator = f"{source_style}{indentation_indicator}{chomp}"
    indentation = " " * content_indent
    body = "".join(f"{indentation}{line}" for line in code.splitlines(keepends=True))
    if not code.endswith("\n"):
        body += "\n"
    return f"{indicator}\n{body}"


def _replace_code_scalar_source(stored_yaml: str, label: str, code: str) -> str:
    root, scalar, content_indent = _code_scalar_source(stored_yaml, label)
    _require_unaliased_value(root, scalar)
    replacement = _render_code_scalar_replacement(stored_yaml, scalar, code, content_indent)
    return stored_yaml[: scalar.start_mark.index] + replacement + stored_yaml[scalar.end_mark.index :]


def _render_code_scalar_replacement(stored_yaml: str, scalar: ScalarNode, code: str, content_indent: int) -> str:
    source_style = "|" if scalar.style == ">" and "\n" in code.rstrip("\n") else scalar.style
    replacement = _render_code_scalar(code, content_indent=content_indent, source_style=source_style)
    header_preserved = False
    # An empty block scalar has no trailing newline to compare, so its clip header would add one to the
    # replacement; only a scalar with content can vouch for the header it carries.
    if scalar.style in {"|", ">"} and source_style == scalar.style and code and scalar.value:
        current_trailing_newlines = len(scalar.value) - len(scalar.value.rstrip("\n"))
        replacement_trailing_newlines = len(code) - len(code.rstrip("\n"))
        current_first_nonempty = next((line for line in scalar.value.splitlines() if line), "")
        replacement_first_nonempty = next((line for line in code.splitlines() if line), "")
        indentation_shape_unchanged = current_first_nonempty[:1].isspace() == replacement_first_nonempty[:1].isspace()
        source = stored_yaml[scalar.start_mark.index : scalar.end_mark.index]
        source_header_end = source.find("\n")
        replacement_header_end = replacement.find("\n")
        if (
            current_trailing_newlines == replacement_trailing_newlines
            and indentation_shape_unchanged
            and min(source_header_end, replacement_header_end) >= 0
        ):
            replacement = source[: source_header_end + 1] + replacement[replacement_header_end + 1 :]
            header_preserved = True
    if scalar.style in {"|", ">"} and not header_preserved:
        source = stored_yaml[scalar.start_mark.index : scalar.end_mark.index]
        source_header_end = source.find("\n")
        replacement_header_end = replacement.find("\n")
        if min(source_header_end, replacement_header_end) >= 0:
            source_header = source[:source_header_end]
            replacement_header = replacement[:replacement_header_end]
            style_index = source_header.find(scalar.style)
            comment_index = source_header.find("#", style_index + 1)
            metadata_prefix = source_header[:style_index] if style_index >= 0 else ""
            comment_suffix = source_header[comment_index - 1 :] if comment_index > 0 else ""
            replacement = metadata_prefix + replacement_header + comment_suffix + replacement[replacement_header_end:]
    return replacement


def _top_level_workflow_blocks(parsed: Any) -> list[Any] | None:
    if not isinstance(parsed, dict):
        return None
    definition = parsed.get("workflow_definition")
    if not isinstance(definition, dict):
        return None
    blocks = definition.get("blocks")
    return blocks if isinstance(blocks, list) else None


def _block_by_label(parsed: dict[str, Any], label: str) -> WorkflowBlockLocation:
    locations = workflow_block_locations(parsed)
    matches = [location for location in locations if str(location.block.get("label") or "") == label]
    if not matches:
        known = ", ".join(sorted(str(location.block.get("label") or "") for location in locations))
        raise BlockEditError(f"No block labelled {label!r}. The workflow has: {known or '(no labelled blocks)'}.")
    if len(matches) > 1:
        paths = ", ".join(location.path for location in matches)
        raise BlockEditError(
            f"{len(matches)} blocks share the label {label!r}; labels must be unique to edit one. Paths: {paths}."
        )
    return matches[0]


def _render_flow_yaml_value(value: Any) -> str:
    rendered = yaml.safe_dump(
        value,
        allow_unicode=True,
        default_flow_style=True,
        sort_keys=False,
        width=_YAML_NO_FOLD_WIDTH,
    )
    return rendered.removesuffix("\n...\n").removesuffix("\n")


def _apply_source_edits(stored_yaml: str, edits: list[tuple[int, int, str]]) -> str:
    result = stored_yaml
    previous_start = len(stored_yaml) + 1
    for start, end, replacement in sorted(edits, reverse=True):
        if start < 0 or end < start or end > len(stored_yaml) or end > previous_start:
            raise BlockEditError("The requested block mutations overlap in the stored YAML.")
        result = result[:start] + replacement + result[end:]
        previous_start = start
    return result


def _mapping_append_index(stored_yaml: str, block_node: MappingNode) -> int:
    if not block_node.value:
        return block_node.end_mark.index
    block_end = block_node.end_mark.index
    lower_bound = block_end if block_end == len(stored_yaml) else stored_yaml.rfind("\n", 0, block_end) + 1
    return max(lower_bound, _node_content_line_end(stored_yaml, block_node.value[-1][1]))


def _render_inserted_fields(fields: dict[str, Any], indent: int) -> str:
    rendered = yaml.safe_dump(fields, allow_unicode=True, sort_keys=False, width=_YAML_NO_FOLD_WIDTH)
    indentation = " " * indent
    return "".join(f"{indentation}{line}" for line in rendered.splitlines(keepends=True))


def _render_node_replacement(stored_yaml: str, value_node: Node, value: Any, minimum_indent: int) -> str:
    replacement = " " * max(0, minimum_indent - value_node.start_mark.column) + _render_flow_yaml_value(value)
    is_multiline_block_value = isinstance(value_node, (MappingNode, SequenceNode)) or (
        isinstance(value_node, ScalarNode) and value_node.style in {"|", ">"}
    )
    if not is_multiline_block_value or value_node.end_mark.line == value_node.start_mark.line:
        return replacement
    if value_node.end_mark.column:
        return f"{replacement}\n{' ' * value_node.end_mark.column}"
    source = stored_yaml[value_node.start_mark.index : value_node.end_mark.index]
    return replacement + ("\n" if source[-1:] == "\n" else "")


def _replace_block_fields_source(stored_yaml: str, label: str, fields: dict[str, Any]) -> str:
    root = compose_no_dates(stored_yaml)
    if root is None:
        raise BlockEditError("The stored workflow has no workflow_definition.blocks to edit.")
    location = _node_location_by_label(root, label)
    _require_unaliased_value(root, location.block)
    edits: list[tuple[int, int, str]] = []
    inserted: dict[str, Any] = {}
    for key, value in fields.items():
        pair = _mapping_node_value(location.block, key)
        if pair is None:
            inserted[key] = value
            continue
        key_node, value_node = pair
        _require_unaliased_value(root, value_node)
        replacement = (
            _render_code_scalar_replacement(stored_yaml, value_node, value, key_node.start_mark.column + 2)
            if key == "code" and isinstance(value, str) and isinstance(value_node, ScalarNode)
            else _render_node_replacement(stored_yaml, value_node, value, key_node.start_mark.column + 2)
        )
        edits.append((value_node.start_mark.index, value_node.end_mark.index, replacement))

    if inserted:
        if location.block.flow_style:
            suffix = ", " if location.block.value else ""
            rendered = _render_flow_yaml_value(inserted)
            edits.append(
                (location.block.end_mark.index - 1, location.block.end_mark.index - 1, suffix + rendered[1:-1])
            )
        else:
            indent = location.block.value[0][0].start_mark.column
            insertion = _mapping_append_index(stored_yaml, location.block)
            prefix = "" if insertion == 0 or stored_yaml[insertion - 1 : insertion] == "\n" else "\n"
            edits.append((insertion, insertion, prefix + _render_inserted_fields(inserted, indent)))
    return _apply_source_edits(stored_yaml, edits)


def _sequence_item_source_span(
    stored_yaml: str, location: WorkflowBlockNodeLocation, value_indent: int
) -> tuple[int, int, str]:
    owner = location.owner
    if owner.flow_style:
        if len(owner.value) == 1:
            return owner.start_mark.index, owner.end_mark.index, "[]"
        if location.index < len(owner.value) - 1:
            return location.block.start_mark.index, owner.value[location.index + 1].start_mark.index, ""
        previous = owner.value[location.index - 1]
        return previous.end_mark.index, location.block.end_mark.index, ""
    if len(owner.value) == 1:
        end = _node_content_line_end(stored_yaml, location.block)
        trailing_newline = "\n" if end > owner.start_mark.index and stored_yaml[end - 1 : end] == "\n" else ""
        return owner.start_mark.index, end, f"{' ' * (value_indent - owner.start_mark.column)}[]{trailing_newline}"
    start = stored_yaml.rfind("\n", 0, location.block.start_mark.index) + 1
    end = _node_content_line_end(stored_yaml, location.block)
    return start, end, ""


def _node_content_line_end(stored_yaml: str, node: Node) -> int:
    # A flow collection's end mark is its closing bracket; a block collection's runs into whatever follows it.
    if isinstance(node, MappingNode) and node.value and not node.flow_style:
        return _node_content_line_end(stored_yaml, node.value[-1][1])
    if isinstance(node, SequenceNode) and node.value and not node.flow_style:
        return _node_content_line_end(stored_yaml, node.value[-1])
    end = node.end_mark.index
    if isinstance(node, ScalarNode) and node.style in {"|", ">"} and node.end_mark.column:
        end = stored_yaml.rfind("\n", 0, end) + 1
    if end > 0 and stored_yaml[end - 1 : end] == "\n":
        return end
    newline = stored_yaml.find("\n", end)
    return newline + 1 if newline >= 0 else len(stored_yaml)


def _unique_nodes(root: Node) -> list[Node]:
    nodes: list[Node] = []
    stack = [root]
    visited: set[int] = set()
    while stack:
        node = stack.pop()
        if id(node) in visited:
            continue
        visited.add(id(node))
        nodes.append(node)
        if isinstance(node, MappingNode):
            stack.extend(child for pair in node.value for child in pair)
        elif isinstance(node, SequenceNode):
            stack.extend(node.value)
    return nodes


def _sequence_value_indent(root: Node, sequence: SequenceNode) -> int:
    nodes = _unique_nodes(root)
    for node in nodes:
        if not isinstance(node, MappingNode):
            continue
        for key_node, value_node in node.value:
            if value_node is sequence:
                return max(int(sequence.start_mark.column), int(key_node.start_mark.column) + 2)
    return int(sequence.start_mark.column)


def stored_workflow_yaml(ember_ctx: Any) -> str:
    """The workflow a block-scoped edit is applied to: the last accepted write, else the turn's draft.

    Every surface that shows the model a block's code must read it from here, or the code it reads
    and the code its edit is anchored against can be two different things.
    """
    latest = getattr(ember_ctx, "last_workflow_yaml", None)
    if isinstance(latest, str) and latest.strip():
        return latest
    stored = getattr(ember_ctx, "workflow_yaml", None)
    return stored if isinstance(stored, str) else ""


def preserve_untouched_block_configuration(
    workflow_yaml: str, prior_definition: WorkflowDefinition | None, *, edited_label: str
) -> str:
    """Reverse known editor-export defaults without reverting explicit draft configuration."""
    if prior_definition is None:
        return workflow_yaml
    prior_blocks = {
        location.block["label"]: location.block
        for location in workflow_block_locations({"workflow_definition": prior_definition.model_dump(mode="json")})
    }
    # ExtractionNode/types.ts initializes this schema when no export schema was authored.
    export_schema_default = {"type": "array", "items": {"type": "object", "properties": {"value": {"type": "string"}}}}
    for location in workflow_block_locations(safe_load_no_dates(workflow_yaml)):
        block = location.block
        label = block.get("label")
        if not isinstance(label, str):
            continue
        prior = prior_blocks.get(label)
        if label == edited_label or prior is None or prior.get("block_type") != block.get("block_type"):
            continue
        fields: dict[str, Any] = {}
        # workflowEditorUtils.blockEngineForWorkflow omits V1 under the legacy default engine.
        # V2/V3 are explicit pins: clearing either selects Default and must survive the repair.
        # The current editor exports a pin as skyvern-1.0 plus the marker, so a pinned block with no engine is a
        # Default pick and must not be re-pinned.
        if (
            block.get("engine") is None
            and prior.get("engine") == RunEngine.skyvern_v1.value
            and not prior.get("engine_pinned")
        ):
            fields["engine"] = prior["engine"]
        if (
            prior.get("engine_pinned")
            and prior.get("engine") == RunEngine.skyvern_v1.value
            and block.get("engine") == RunEngine.skyvern_v1.value
            and not block.get("engine_pinned")
        ):
            fields["engine_pinned"] = True
        # The editor writes node.data.label as a task block's title.
        if "title" in prior and block.get("title") == label and prior["title"] != label:
            fields["title"] = prior["title"]
        if (
            block.get("block_type") == "extraction"
            and not block.get("export_enabled")
            and not prior.get("export_enabled")
            and prior.get("export_data_schema") is None
            and block.get("export_data_schema") == export_schema_default
        ):
            fields["export_data_schema"] = None
        if fields:
            workflow_yaml = _replace_block_fields_source(workflow_yaml, label, fields)
    return workflow_yaml


def _code_blocks(workflow_yaml: str | None) -> list[dict[str, Any]]:
    try:
        locations = workflow_block_locations(safe_load_no_dates(workflow_yaml or ""))
    except yaml.YAMLError:
        return []
    blocks = [location.block for location in locations]
    return [
        block for block in blocks if is_code_block_type(block.get("block_type")) and isinstance(block.get("code"), str)
    ]


def mark_page_waits_in_yaml(workflow_yaml: str, *earlier_yamls: str | None) -> str:
    """Code that Ember writes or changes waits for its page; a step whose code it leaves alone keeps its value."""
    blocks = _code_blocks(workflow_yaml)
    labels = [block.get("label") for block in blocks]
    earlier = [block for earlier_yaml in earlier_yamls for block in _code_blocks(earlier_yaml)]
    for block in blocks:
        same_code = [step for step in earlier if step["code"].strip() == block["code"].strip()]
        label = block.get("label")
        if label not in [step.get("label") for step in same_code]:
            # A step with this code that is gone has a new name now. Only one block can be that step.
            label = next((step.get("label") for step in same_code if step.get("label") not in labels), None)
            labels.append(label)
        values = [step.get("waits_for_page") for step in same_code if step.get("label") == label]
        waits = True if not values or True in values else values[0]
        if block.get("waits_for_page") is not waits:
            # Two blocks with one label can't be told apart here; the save refuses them later.
            with suppress(BlockEditError):
                fields = {"waits_for_page": waits}
                workflow_yaml = _replace_block_fields_source(workflow_yaml, str(block.get("label")), fields)
    return workflow_yaml


def _can_have_sensitivity(parameter: object) -> TypeGuard[dict[str, Any]]:
    return (
        isinstance(parameter, dict)
        and isinstance(parameter.get("key"), str)
        and parameter.get("parameter_type") == ParameterType.WORKFLOW
        and parameter.get("workflow_parameter_type") != WorkflowParameterType.CREDENTIAL_ID
    )


def named_input_sensitivities(document: object) -> dict[str, str]:
    """The sensitivity of each input that a parsed workflow document or a stored proposal names one for."""
    definition = document.get("workflow_definition") if isinstance(document, dict) else None
    parameters = definition.get("parameters") if isinstance(definition, dict) else None
    return {
        parameter["key"]: parameter["sensitivity"]
        for parameter in (parameters if isinstance(parameters, list) else [])
        if _can_have_sensitivity(parameter) and parameter.get("sensitivity") in list(WorkflowParameterSensitivity)
    }


def fill_input_sensitivities_in_yaml(workflow_yaml: str, known: Mapping[str, str]) -> tuple[str, dict[str, str]]:
    """An input that the YAML lists without a sensitivity gets the known one. Also returns what was filled in."""
    parsed, definition = _parsed_workflow_definition(workflow_yaml)
    listed = definition.get("parameters")
    parameters = list(listed) if isinstance(listed, list) else []
    filled: dict[str, str] = {}
    for index, parameter in enumerate(parameters):
        if _can_have_sensitivity(parameter) and parameter.get("sensitivity") is None and parameter["key"] in known:
            filled[parameter["key"]] = known[parameter["key"]]
            # A copy, because a YAML anchor can make the same mapping a part of a step.
            parameters[index] = {**parameter, "sensitivity": known[parameter["key"]]}
    if not filled:
        return workflow_yaml, filled
    definition["parameters"] = parameters
    return dump_workflow_yaml(parsed), filled


def stored_block_code(stored_yaml: str, label: str, *, allow_empty: bool = False) -> str | None:
    """The code ``apply_block_edit`` would anchor an edit to ``label`` against, if any.

    ``allow_empty`` lets callers that replace a complete scalar distinguish a valid empty CodeBlock
    placeholder from a missing label or non-string code field.
    """
    if not label or not stored_yaml.strip():
        return None
    try:
        parsed = safe_load_no_dates(stored_yaml)
    except Exception:
        return None
    if not isinstance(parsed, dict):
        return None
    try:
        block = _block_by_label(parsed, label).block
    except BlockEditError:
        return None
    code = block.get("code")
    return code if isinstance(code, str) and (allow_empty or code.strip()) else None


def apply_block_edit(
    stored_yaml: str,
    label: str,
    *,
    expected_code: str | None = None,
    replacement_code: str | None = None,
    fields: dict[str, Any] | None = None,
) -> str:
    """Apply an edit to one block and return the whole workflow, leaving every other block untouched.

    A code edit is anchored: ``expected_code`` must appear exactly once in the block's current code, so
    an edit written against a stale copy fails loudly instead of overwriting whatever is there now.
    """
    try:
        parsed = safe_load_no_dates(stored_yaml)
    except Exception as exc:
        raise BlockEditError(f"The stored workflow is not parseable: {exc}") from exc
    if not isinstance(parsed, dict) or _top_level_workflow_blocks(parsed) is None:
        raise BlockEditError("The stored workflow has no workflow_definition.blocks to edit.")
    block = _block_by_label(parsed, label).block

    edited_code: str | None = None
    if expected_code is not None or replacement_code is not None:
        if expected_code is None or replacement_code is None:
            raise BlockEditError("A code edit needs both expected_code and replacement_code.")
        current = block.get("code")
        if not isinstance(current, str):
            raise BlockEditError(f"Block {label!r} has no code to edit; use fields for its settings.")
        occurrences = current.count(expected_code)
        if occurrences == 0:
            raise BlockEditError(
                f"expected_code was not found in block {label!r}. It has changed since you read it. "
                f"Its code is now:\n{current}\n"
                "Rewrite the edit against exactly that text."
            )
        if occurrences > 1:
            raise BlockEditError(
                f"expected_code appears {occurrences} times in block {label!r}; include enough "
                f"surrounding lines to identify one occurrence. Its code is now:\n{current}"
            )
        edited_code = current.replace(expected_code, replacement_code, 1)

    if edited_code is not None and not fields:
        return _replace_code_scalar_source(stored_yaml, label, edited_code)
    mutations = dict(fields or {})
    if edited_code is not None and "code" not in mutations:
        mutations["code"] = edited_code
    return _replace_block_fields_source(stored_yaml, label, mutations)


def _merge_new_workflow_parameters(parsed: dict[str, Any], parameters: list[Any]) -> None:
    definition = parsed["workflow_definition"]
    existing = definition.get("parameters")
    if not isinstance(existing, list):
        existing = []
    declared = {str(p.get("key") or "") for p in existing if isinstance(p, dict)}
    for parameter in parameters:
        if not isinstance(parameter, dict):
            raise BlockEditError("Each entry in parameters must be a mapping with a key.")
        key = str(parameter.get("key") or "")
        if not key:
            raise BlockEditError("Each entry in parameters needs a key.")
        # Declaring is additive only: a key the workflow already has keeps its current definition.
        if key in declared:
            continue
        existing.append(parameter)
        declared.add(key)
    definition["parameters"] = existing


def tool_call_submitted_yaml(arguments: Mapping[str, Any]) -> str | None:
    """The YAML a write tool call submitted: accepts ``workflow`` or ``block`` objects and ``workflow_yaml`` or ``block_yaml`` strings, returning the corresponding YAML."""
    for key in ("workflow", "block"):
        structured = arguments.get(key)
        if isinstance(structured, dict):
            return dump_workflow_yaml(structured)
    for key in ("workflow_yaml", "block_yaml"):
        legacy = arguments.get(key)
        if isinstance(legacy, str):
            return legacy
    return None


def add_block_to_workflow(
    stored_yaml: str,
    after_label: str,
    block_yaml: str,
    *,
    parameters: list[Any] | None = None,
) -> str:
    """Splice one new block into the list holding ``after_label``, at any depth, handing it the predecessor's
    ``next_block_label``, and return the whole workflow. A version 1 top level runs in list order, so it is only inserted."""
    try:
        parsed = safe_load_no_dates(stored_yaml)
    except Exception as exc:
        raise BlockEditError(f"The stored workflow is not parseable: {exc}") from exc
    blocks = _top_level_workflow_blocks(parsed)
    if blocks is None:
        raise BlockEditError("The stored workflow has no workflow_definition.blocks to edit.")
    location = _block_by_label(parsed, after_label)
    predecessor = location.block

    try:
        new_block = safe_load_no_dates(block_yaml)
    except Exception as exc:
        raise BlockEditError(f"block_yaml is not parseable: {exc}") from exc
    if not isinstance(new_block, dict):
        raise BlockEditError("block_yaml must be a single block mapping.")
    new_label = str(new_block.get("label") or "")
    if not new_label:
        raise BlockEditError("The new block needs a label.")
    known = sorted(str(location.block.get("label") or "") for location in workflow_block_locations(parsed))
    if new_label in known:
        raise BlockEditError(
            f"A block labelled {new_label!r} already exists. The workflow has: {', '.join(known)}. "
            "Use edit_block to change it, or give the new block a different label."
        )

    if location.owner is blocks and runs_in_list_order(parsed["workflow_definition"]):
        new_block.pop("next_block_label", None)
    else:
        new_block["next_block_label"] = predecessor.get("next_block_label")
        predecessor["next_block_label"] = new_label
    location.owner.insert(location.index + 1, new_block)

    if parameters:
        _merge_new_workflow_parameters(parsed, parameters)
    return dump_escaped_yaml(parsed)


def _node_parameter_key(node: Node) -> str | None:
    key_pair = _mapping_node_value(node, "key")
    return key_pair[1].value if key_pair and isinstance(key_pair[1], ScalarNode) else None


def _parameter_removal_edits(stored_yaml: str, root: Node, keys: set[str]) -> list[tuple[int, int, str]]:
    definition_pair = _mapping_node_value(root, "workflow_definition")
    parameters_pair = _mapping_node_value(definition_pair[1], "parameters") if definition_pair else None
    owner = parameters_pair[1] if parameters_pair else None
    if not isinstance(owner, SequenceNode):
        raise BlockEditError("The stored workflow has no workflow_definition.parameters list to edit.")
    _require_unaliased_value(root, owner)
    removed = {
        index: item
        for index, item in enumerate(owner.value)
        if isinstance(item, MappingNode) and _node_parameter_key(item) in keys
    }
    if unwritten := keys - {_node_parameter_key(item) for item in removed.values()}:
        raise BlockEditError(
            f"Workflow input {', '.join(repr(key) for key in sorted(unwritten))} is declared through a YAML "
            "merge key, so it cannot be removed."
        )
    _require_unaliased_nodes(root, [node for item in removed.values() for node in _unique_nodes(item)])
    if owner.flow_style:
        kept = [item for index, item in enumerate(owner.value) if index not in removed]
        if any(
            item.start_mark.index < owner.start_mark.index or item.end_mark.index > owner.end_mark.index
            for item in kept
        ):
            raise BlockEditError("A kept workflow input is a YAML alias, so the inputs list cannot be edited.")
        kept_source = ", ".join(stored_yaml[item.start_mark.index : item.end_mark.index] for item in kept)
        return [(owner.start_mark.index, owner.end_mark.index, f"[{kept_source}]")]
    value_indent = _sequence_value_indent(root, owner)
    if len(removed) == len(owner.value):
        end = _node_content_line_end(stored_yaml, owner.value[-1])
        trailing_newline = "\n" if stored_yaml[end - 1 : end] == "\n" else ""
        return [(owner.start_mark.index, end, f"{' ' * (value_indent - owner.start_mark.column)}[]{trailing_newline}")]
    return [
        _sequence_item_source_span(
            stored_yaml,
            WorkflowBlockNodeLocation(item, owner, index, f"workflow_definition.parameters[{index}]"),
            value_indent,
        )
        for index, item in removed.items()
    ]


def delete_block_from_workflow(stored_yaml: str, label: str, *, remove_parameters: list[str] | None = None) -> str:
    """Remove one block by label, plus any named workflow inputs, and return the whole workflow.
    Deletion is an explicit operation, so a submission that omits a block is never read as a request to remove it."""
    try:
        parsed = safe_load_no_dates(stored_yaml)
    except Exception as exc:
        raise BlockEditError(f"The stored workflow is not parseable: {exc}") from exc
    if not isinstance(parsed, dict) or _top_level_workflow_blocks(parsed) is None:
        raise BlockEditError("The stored workflow has no workflow_definition.blocks to edit.")
    _block_by_label(parsed, label)
    removed_keys = list(dict.fromkeys(remove_parameters or []))
    if removed_keys:
        declared = declared_workflow_parameter_keys(parsed)
        unknown = [key for key in removed_keys if key not in declared]
        if unknown:
            raise BlockEditError(
                f"No workflow input named {', '.join(repr(key) for key in unknown)}. "
                f"The workflow declares: {', '.join(sorted(declared)) or 'none'}."
            )

    root = compose_no_dates(stored_yaml)
    if root is None:
        raise BlockEditError("The stored workflow has no workflow_definition.blocks to edit.")
    target = _node_location_by_label(root, label)
    _require_unaliased_value(root, target.block)
    _require_unaliased_value(root, target.owner)
    target_start, target_end, replacement = _sequence_item_source_span(
        stored_yaml, target, _sequence_value_indent(root, target.owner)
    )
    _require_unaliased_nodes(
        root,
        [
            node
            for node in _unique_nodes(root)
            if target_start <= node.start_mark.index and node.end_mark.index <= target_end
        ],
    )
    edits = [(target_start, target_end, replacement)]
    seen_pointer_spans: set[tuple[int, int]] = set()
    for mapping in workflow_link_node_mappings(root):
        pointer_pair = _mapping_node_value(mapping, "next_block_label")
        pointer = pointer_pair[1] if pointer_pair else None
        if not isinstance(pointer, ScalarNode) or pointer.value != label:
            continue
        if target_start <= pointer.start_mark.index and pointer.end_mark.index <= target_end:
            continue
        span = (pointer.start_mark.index, pointer.end_mark.index)
        if span in seen_pointer_spans:
            continue
        _require_unaliased_value(root, mapping)
        _require_unaliased_value(root, pointer)
        seen_pointer_spans.add(span)
        edits.append((pointer.start_mark.index, pointer.end_mark.index, "null"))
    if removed_keys:
        edits.extend(_parameter_removal_edits(stored_yaml, root, set(removed_keys)))
    return _apply_source_edits(stored_yaml, edits)

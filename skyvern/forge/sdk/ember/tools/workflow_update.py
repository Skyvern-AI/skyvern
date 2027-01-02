from __future__ import annotations

import ast
import copy
import hashlib
import json
import keyword
import re
import textwrap
from collections.abc import Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from enum import StrEnum
from typing import Annotated, Any, Literal, NamedTuple, Protocol, cast, runtime_checkable

import structlog
import yaml
from pydantic import AliasChoices, BaseModel, Field, TypeAdapter, ValidationError
from pydantic_core import to_jsonable_python

from skyvern.constants import DEFAULT_WORKFLOW_TITLES
from skyvern.exceptions import SkyvernHTTPException
from skyvern.forge import app
from skyvern.forge.sdk.api.llm.schema_validator import validate_schema
from skyvern.forge.sdk.core.signing_secrets import SigningScope, stored_digests
from skyvern.forge.sdk.db.exceptions import EmberProposalConflictError, EmberProposalConflictReason
from skyvern.forge.sdk.ember.agent_context import ScoutedInteraction
from skyvern.forge.sdk.ember.author_time_block import (
    CODE_SAFETY_BLOCK_ID,
    CREDENTIAL_SCOUT_BLOCK_ID,
    AuthorTimeBlock,
)
from skyvern.forge.sdk.ember.block_type_aliases import normalize_ember_block_type_alias
from skyvern.forge.sdk.ember.blocker_signal import (
    clear_active_run_evidence_on_workflow_edit,
    contains_internal_machinery_leak,
)
from skyvern.forge.sdk.ember.build_test_outcome import (
    BuildTestOutcomeReasonCode,
    CodeSafetyRejectionFact,
    RecordedBuildTestOutcome,
    record_build_test_outcome,
    recorded_outcome_from_author_time_reject,
    redacted_terminal_text,
)
from skyvern.forge.sdk.ember.canonical_ownership import workflow_content_fingerprint
from skyvern.forge.sdk.ember.code_block_preflight import (
    WRAPPER_SCOPE_GLOBAL_REASON_CODE,
    CodeBlockPreflightDiagnostic,
    advisory_code_block_diagnostics,
    scanner_advisory_diagnostics,
)
from skyvern.forge.sdk.ember.code_block_synthesis import wrapped_code_ast as _wrapped_code_ast
from skyvern.forge.sdk.ember.code_write_diff import CodeWriteDiff, build_code_write_diffs
from skyvern.forge.sdk.ember.composition_evidence import (
    normalize_block_observation_refs,
)
from skyvern.forge.sdk.ember.context import (
    CanonicalWorkflowUnavailableFacts,
    CodeAuthoringRepairContext,
    EmberContext,
    ProposalDisposition,
    ember_sees_notes,
    record_kept_note_texts,
)
from skyvern.forge.sdk.ember.credential_fill_fields import CredentialFillField
from skyvern.forge.sdk.ember.narration import CODE_REPAIR_PROGRESS_SURFACE_KIND, CODE_REPAIR_PROGRESS_TEXT
from skyvern.forge.sdk.ember.output_contracts import (
    code_block_available_contracts_by_label,
    declared_workflow_parameter_keys,
)
from skyvern.forge.sdk.ember.output_utils import (
    _BUILD_TEST_WORKFLOW_MAX_CHARS,
    INTERNAL_VALIDATION_FAILURE_PREFIX,
    sanitize_block_label_for_display,
)
from skyvern.forge.sdk.ember.request_policy import (
    REQUESTED_OUTPUT_PATH_MINT_SOURCES,
    CompletionCriterion,
    JudgmentPredicate,
    RequestedOutputEvidenceSource,
    _coerce_requested_output_evidence_source,
    _is_judgment_boolean_criterion,
)
from skyvern.forge.sdk.ember.review_gate import CODE_BLOCK_NON_IDENTITY_KEYS
from skyvern.forge.sdk.ember.runtime import AgentContext
from skyvern.forge.sdk.ember.schema_incompatibility import (
    SCHEMA_INCOMPATIBILITY_REASON_CODE,
    SchemaIncompatibility,
    merge_schema_incompatibilities,
    render_schema_incompatibility_agent_steer,
    render_schema_incompatibility_user_reason,
)
from skyvern.forge.sdk.ember.secret_scrub import registered_secret_field_values, scrub_secrets_from_text
from skyvern.forge.sdk.ember.streaming_adapter import emit_workflow_draft, maybe_emit_design_end
from skyvern.forge.sdk.ember.tracing_setup import ember_span
from skyvern.forge.sdk.ember.workflow_credential_utils import (
    parse_workflow_yaml,
    workflow_blocks,
)
from skyvern.forge.sdk.ember.workflow_yaml import (
    UNPARSED_TEXT_LOCATION,
    SecretFieldLocation,
    _canonicalize_ember_proxy_location,
    _normalize_ember_yaml,
    _normalize_ember_yaml_with_dropped_links,
    _process_workflow_yaml,
    _repair_next_block_label_chain,
    dump_workflow_yaml,
    effective_completion_contract,
    fill_input_sensitivities_in_yaml,
    inherited_header_settings,
    inherited_workflow_settings,
    mark_page_waits_in_yaml,
    merge_extra_http_headers,
    merge_private_workflow_settings,
    named_input_sensitivities,
    new_secret_field_locations,
    private_workflow_settings_from_yaml,
    promises_by_file,
    reconcile_workflow_completion_contract,
    resolve_cdp_connect_headers,
    resolve_proxy_location,
    resolve_totp_identifier,
    resolve_totp_verification_url,
    resolve_webhook_callback_url,
    runner_code_block_associations,
    stated_promises,
    submitted_private_workflow_settings,
    with_workflow_yaml_title,
    workflow_setting_inherits,
    workflow_yaml_title,
)
from skyvern.forge.sdk.schemas.ember import (
    EMBER_PRIVATE_SETTINGS_KEY,
    EMBER_PROPOSAL_CODE_ARTIFACT_METADATA_KEY,
    EMBER_PROPOSAL_UNVALIDATED_KEY,
    EMBER_PROPOSAL_YAML_KEY,
    ember_proposal_metadata,
)
from skyvern.forge.sdk.workflow.authoring_yaml import strip_runtime_block_fields, workflow_to_authoring_yaml
from skyvern.forge.sdk.workflow.block_notes import (
    carry_block_notes_from_versions,
    drop_submitted_note_fields,
    stored_notes_for_labels,
)
from skyvern.forge.sdk.workflow.code_block_security import CodeBlockSecurityError, author_time_code_security_errors
from skyvern.forge.sdk.workflow.code_block_steps import (
    bind_referenced_parameters_in_yaml,
    carry_user_owned_goals_in_yaml,
    fill_missing_code_block_goals_in_yaml,
    user_owned_goal_carry_disclosure,
)
from skyvern.forge.sdk.workflow.exceptions import BaseWorkflowHTTPException, InsecureCodeDetected
from skyvern.forge.sdk.workflow.models.block import CodeBlock
from skyvern.forge.sdk.workflow.models.parameter import WorkflowParameterSensitivity
from skyvern.forge.sdk.workflow.models.workflow import Workflow, WorkflowDefinition
from skyvern.forge.sdk.workflow.private_settings import (
    PRIVATE_WORKFLOW_SETTINGS_FIELDS,
    strip_private_workflow_settings,
)
from skyvern.forge.sdk.workflow.reached_download_target import (
    REGISTERED_DOWNLOAD_OUTPUT_KEYS,
    code_captures_download,
    code_uses_download_claim,
)
from skyvern.forge.sdk.workflow.runtime_completion import CompletionCriterion as ContractCriterion
from skyvern.forge.sdk.workflow.runtime_completion import contract_from_code_artifact_metadata
from skyvern.forge.sdk.workflow.secret_encryption import mask_workflow_definition_secrets
from skyvern.schemas.proxy_location import ProxyLocationInput, runtime_proxy_location
from skyvern.schemas.workflows import (
    BLOCK_TYPE_MAP,
    BLOCK_YAML_SUBCLASSES,
    BlockType,
    CodeBlockYAML,
    ForLoopBlockYAML,
    WhileLoopBlockYAML,
    WorkflowCreateYAMLRequest,
    WorkflowParameterYAML,
)
from skyvern.utils.raw_secret_redaction import redact_raw_secrets_for_prompt
from skyvern.utils.secret_headers import SECRET_HEADER_MASK, merge_masked_headers
from skyvern.utils.url_validators import validate_webhook_url
from skyvern.utils.yaml_loader import safe_load_no_dates

from ._shared import (
    _enum_or_string_name,
    _proxy_location_trace_value,
    _raw_yaml_proxy_location,
)
from .banned_blocks import (
    CREDENTIAL_CODE_ACCESSORS,
    _ember_authoring_capability,
    _stated_value,
    reject_authoring_violations,
)
from .credentials import (
    _credential_id_misbinding_findings,
    _credential_reference_validation_error,
    bitwarden_binding_change_error,
    canonicalize_named_connection_bindings,
    import_bound_vault_logins,
    resolve_google_sheet_tabs_from_gid,
)
from .frontier import (
    _get_prior_workflow,
    _invalidate_verified_state_on_edit,
)
from .guardrails import _authority_tool_error

LOG = structlog.get_logger()


class BlockObservationRef(BaseModel):
    label: str
    observation_step: Annotated[int, Field(ge=0)]


ArtifactEvidenceStatus = Literal["satisfied", "missing", "diagnostic_only", "observed_not_verified"]
ExtractionSchemaProvenance = Literal["self_authored", "user_edited"]
SelectedExtractionMetadataDisposition = Literal[
    "none",
    "self_authored_extraction_preserved",
    "sibling_or_suffix_extraction_preserved",
]


class CodeArtifactClaimedOutcome(BaseModel):
    id: str = ""
    scope: str = ""
    text: str = ""
    status: ArtifactEvidenceStatus = "observed_not_verified"
    depends_on: list[str] = Field(default_factory=list, description="Page-dependency ids this claim relies on.")
    covered_criteria: list[str] = Field(default_factory=list, description="Completion-criterion ids this claim covers.")
    criteria_ids: list[str] = Field(default_factory=list)
    goal_value_paths: list[str] = Field(
        default_factory=list,
        description=(
            "Output JSON paths that carry the goal values for this claim, for example "
            "`records[].number` or `records[].expiration_date`."
        ),
    )
    extraction_schema: str | None = Field(
        default=None,
        description=(
            "JSON Schema the user confirmed for this claim's extraction shape, serialized as a JSON "
            'string (an object, or `{"type":"array","items":{...}}` for repeated records). Named '
            "fields, types, and nesting the `goal_value_paths` index into; the block return is conformed "
            "and validated against it."
        ),
    )
    extraction_schema_provenance: ExtractionSchemaProvenance | None = None
    evidence_refs: list[str] = Field(default_factory=list)
    observation_refs: list[str] = Field(default_factory=list)
    required_tokens: list[str] = Field(default_factory=list)
    entities: list[str] = Field(default_factory=list)


class CodeArtifactPageDependency(BaseModel):
    id: str = ""
    scope: str = ""
    status: ArtifactEvidenceStatus = "observed_not_verified"
    url_hint: str | None = None
    page_state_hint: str | None = None
    required_affordances: list[str] = Field(default_factory=list)
    required_outcomes: list[str] = Field(default_factory=list)
    evidence_refs: list[str] = Field(default_factory=list, description="Dependency-scoped evidence_ref ids.")
    observation_refs: list[str] = Field(default_factory=list, description="Dependency-scoped observation_ref ids.")


class CodeArtifactCompletionCriterion(BaseModel):
    id: str = ""
    text: str = ""
    level: Literal["terminal", "outcome", "prefix", "method"] = "terminal"
    outcome: str | None = None
    terminal: bool | None = None
    output_path: str | None = None
    requested_output_evidence_source: RequestedOutputEvidenceSource | None = None
    deliverable_kind: Literal["registered_download", "generated_file"] | None = Field(
        default=None,
        description=(
            "Set only when this criterion promises the user a file. `registered_download`: a file the site serves and "
            "the browser downloads. `generated_file`: a file the workflow builds itself and publishes with "
            "`publish_file`, such as a screenshot or report. Run finalization verifies the matching "
            "execution-layer registration: a published file never satisfies `registered_download`, a site download "
            "never satisfies `generated_file`, and authored code output satisfies neither."
        ),
    )
    judgment_predicate: JudgmentPredicate | None = Field(
        default=None,
        description=(
            "For a judgment-boolean criterion, the closed-vocabulary page-evidence predicate the "
            "independent post-run packet decides this boolean by (e.g. `login_gate_blocks_target`)."
        ),
    )
    judgment_polarity_when_holds: bool | None = Field(
        default=None,
        description="The emitted boolean value that corresponds to `judgment_predicate` holding on the packet.",
    )


class CodeArtifactScopedRef(BaseModel):
    claim_id: str | None = None
    dependency_id: str | None = None
    criterion_id: str | None = None
    evidence_ref: str | None = None
    observation_ref: str | None = None
    status: ArtifactEvidenceStatus = Field(
        default="observed_not_verified", validation_alias=AliasChoices("status", "evidence_status")
    )
    source_tool: str | None = None
    observation_step: Annotated[int, Field(ge=0)] | None = None
    run_sample_id: str | None = None
    current_url: str | None = None
    source_label: str | None = None
    checkpoint_next_mode: Literal["advance", "stop"] | None = None


class CodeArtifactTerminalVerifierExpectation(BaseModel):
    id: str = ""
    text: str = ""
    criteria_ids: list[str] = Field(default_factory=list)
    claimed_outcome_ids: list[str] = Field(default_factory=list)
    goal_value_paths: list[str] = Field(
        default_factory=list,
        description="Output JSON paths terminal verification should treat as goal-value evidence.",
    )
    extraction_schema: str | None = Field(
        default=None,
        description="JSON Schema (serialized JSON string) of the confirmed extraction shape terminal verification expects.",
    )
    extraction_schema_provenance: ExtractionSchemaProvenance | None = None


class CodeArtifactExplorationObservation(BaseModel):
    id: str = ""
    text: str = ""
    status: Literal["observed_not_verified"] = Field(
        default="observed_not_verified",
        validation_alias=AliasChoices("status", "evidence_status"),
    )
    observation_ref: str | None = None
    source_tool: str | None = None
    observation_step: Annotated[int, Field(ge=0)] | None = None
    current_url: str | None = None
    source_label: str | None = None
    checkpoint_next_mode: Literal["advance", "stop"] | None = None


class CodeArtifactInputBinding(BaseModel):
    """An explicit model-owned workflow-key to factual scout-input binding."""

    parameter_key: str
    input_id: str | None = None
    credential_id: str | None = None
    credential_field: CredentialFillField | None = None


class CodeArtifactMetadata(BaseModel):
    artifact_id: str | None = Field(
        default=None,
        description="Stable artifact id supplied by the author; never generated or replaced by the server.",
    )
    block_label: str | None = Field(
        default=None, description="Label of the authored `code` block this artifact describes."
    )
    block_id: str | None = None
    declared_goal: str = Field(
        default="",
        description=(
            "The durable goal this block accomplishes; model-owned. First one sentence stating the outcome once the "
            "block has succeeded as a fact, never as a task ('Determine whether ...'), with no actions, conditions or "
            "'after' clauses: for a block that acts on the page, only the visible page state a person sees, showing "
            "every value it returns as it appears there, with no 'returns' clause; for a block that makes no page "
            "call, starting with the keys of the values it returns and what each holds, not what it computes; any "
            "other value the page never shows (a computed value, a downloaded or attached file's name) also by its "
            "returned key. Never say what the block does not do. Then the route that reaches it: for a block that acts "
            "on the page, page, controls by visible label or role and action order, never a data structure; for every "
            "block, inputs by workflow parameter name or an earlier block's `<label>_output` (never a value) and what "
            "it computes from them."
        ),
    )
    claimed_outcomes: list[CodeArtifactClaimedOutcome] = Field(
        default_factory=list,
        description=(
            "Outcomes this block claims. Each claim links `depends_on` page-dependency ids, covered "
            "criterion ids, and claim-scoped observation/evidence refs; a `satisfied` claim additionally "
            "requires claim-scoped `evidence_refs`. Every link is supplied by the author."
        ),
    )
    page_dependencies: list[CodeArtifactPageDependency] = Field(
        default_factory=list,
        description=(
            "Pages or states the code depends on; non-`missing` rows carry scoped evidence or observation refs."
        ),
    )
    completion_criteria: list[CodeArtifactCompletionCriterion] = Field(
        default_factory=list,
        description="Completion criteria; include at least one `terminal` criterion.",
    )
    evidence_refs: list[CodeArtifactScopedRef] = Field(
        default_factory=list,
        description=(
            "Artifact-level refs: each entry carries its ref id, a scoped id (claim/dependency/criterion), "
            "and `source_tool` unless status is `missing`."
        ),
    )
    observation_refs: list[CodeArtifactScopedRef] = Field(
        default_factory=list,
        description=("Artifact-level observation refs; same shape rules as `evidence_refs`."),
    )
    terminal_verifier_expectations: list[CodeArtifactTerminalVerifierExpectation] = Field(
        default_factory=list,
        description="What terminal verification must observe; link `criteria_ids` or `claimed_outcome_ids`.",
    )
    exploration_observations: list[CodeArtifactExplorationObservation] = Field(
        default_factory=list,
        description="Scout-time observations; status stays `observed_not_verified` until verification passes.",
    )
    input_bindings: list[CodeArtifactInputBinding] = Field(
        default_factory=list,
        description=(
            "Explicit parameter-key bindings to an ordinary same-turn input_id or an exact "
            "credential_id/credential_field identity from the scout facts."
        ),
    )


_CODE_ARTIFACT_REQUIRED_LIST_FIELDS = (
    "claimed_outcomes",
    "page_dependencies",
    "completion_criteria",
    "terminal_verifier_expectations",
)


def _code_artifact_metadata_as_tool_argument(
    metadata: list[CodeArtifactMetadata] | None,
) -> list[dict[str, Any]]:
    if not metadata:
        return []
    return [item.model_dump(mode="json", exclude_none=True) for item in metadata]


def _format_code_artifact_violations(violations: list[str]) -> str:
    # Surface every contract violation at once so the agent fixes them in a single
    # update instead of round-tripping one error per `update_and_run_blocks` call.
    if len(violations) == 1:
        return violations[0]
    numbered = "\n".join(f"{index}. {message}" for index, message in enumerate(violations, start=1))
    return f"Artifact metadata has {len(violations)} contract violations; fix all of them in one update:\n{numbered}"


def _code_artifact_validation_error_message(exc: ValidationError) -> str:
    # Build from loc/type only; pydantic's str(exc) embeds input_value, which would
    # carry submitted metadata values onto the scrubbing-exempt durable span.
    parts = [
        f"{'.'.join(str(loc) for loc in err.get('loc', ()))}: {err.get('type', 'invalid')}" for err in exc.errors()
    ]
    detail = "; ".join(part for part in parts if part) or "schema validation failed"
    return f"Artifact metadata is malformed ({detail})."


class CodeArtifactNormalization(NamedTuple):
    normalized: dict[str, dict[str, Any]]
    error: str | None
    violations: list[str]
    offending_labels: list[str]
    schema_incompatibilities: list[SchemaIncompatibility] = []


def _normalize_code_artifact_metadata(
    raw_metadata: Any,
    workflow_yaml: str,
    *,
    scout_trajectory: list[ScoutedInteraction] | None = None,
    verified_runtime_output_paths_by_label: Mapping[str, set[str]] | None = None,
) -> tuple[dict[str, dict[str, Any]], str | None]:
    result = _normalize_code_artifact_metadata_detailed(
        raw_metadata,
        workflow_yaml,
        scout_trajectory=scout_trajectory,
        verified_runtime_output_paths_by_label=verified_runtime_output_paths_by_label,
    )
    return result.normalized, result.error


def _normalize_code_artifact_metadata_detailed(
    raw_metadata: Any,
    workflow_yaml: str,
    *,
    scout_trajectory: list[ScoutedInteraction] | None = None,
    verified_runtime_output_paths_by_label: Mapping[str, set[str]] | None = None,
) -> CodeArtifactNormalization:
    """Normalize submitted artifact metadata at the persist seam.

    Submitted metadata is validated without re-keying entries or minting identities or fields.
    Returns the per-violation list and offending labels alongside the batched error for telemetry."""
    if raw_metadata in (None, [], {}):
        return CodeArtifactNormalization({}, None, [], [])
    items = _code_artifact_metadata_items(raw_metadata)
    code_blocks = _workflow_yaml_code_blocks_by_label(workflow_yaml)
    violations: list[str] = []
    offending_labels: list[str] = []
    schema_incompatibilities: list[SchemaIncompatibility] = []
    anchored: list[dict[str, Any]] = []
    seen_labels: set[str] = set()
    for raw_item in items:
        try:
            metadata = (
                raw_item
                if isinstance(raw_item, CodeArtifactMetadata)
                else CodeArtifactMetadata.model_validate(raw_item)
            )
        except ValidationError as exc:
            violations.append(_code_artifact_validation_error_message(exc))
            continue
        dumped = metadata.model_dump(mode="json", exclude_none=True)
        label = str(dumped.get("block_label") or "").strip()
        if not label or label not in code_blocks:
            violations.append(
                "Artifact metadata requires an exact `block_label` that names a submitted code block"
                + (f"; `{label}` is not present." if label else ".")
            )
            continue
        if label in seen_labels:
            violations.append(f"Artifact metadata for `{label}` is duplicated; submit exactly one row.")
            continue
        seen_labels.add(label)
        dumped["block_label"] = label
        anchored.append(dumped)

    normalized: dict[str, dict[str, Any]] = {}
    parsed_workflow = parse_workflow_yaml(workflow_yaml)
    declared_parameter_keys = (
        declared_workflow_parameter_keys(parsed_workflow) if isinstance(parsed_workflow, Mapping) else set()
    )
    for dumped in anchored:
        label = str(dumped["block_label"])
        artifact_id = str(dumped.get("artifact_id") or "").strip()
        identity_violations: list[str] = []
        if not artifact_id.startswith("code_artifact:"):
            identity_violations.append(
                f"Artifact metadata for `{label}` requires an explicit `artifact_id` beginning with `code_artifact:`."
            )
        submitted_block_id = str(dumped.get("block_id") or "").strip()
        workflow_block_id = str(code_blocks[label].get("block_id") or code_blocks[label].get("id") or "").strip()
        if submitted_block_id and workflow_block_id and submitted_block_id != workflow_block_id:
            identity_violations.append(
                f"Artifact metadata for `{label}` has `block_id` `{submitted_block_id}` which does not match the submitted block."
            )
        item_violations: list[str] = list(identity_violations)
        declared_goal = str(dumped.get("declared_goal") or "").strip()
        if not declared_goal:
            item_violations.append(f"Artifact metadata for `{label}` requires a non-empty `declared_goal`.")
        for field_name in _CODE_ARTIFACT_REQUIRED_LIST_FIELDS:
            value = dumped.get(field_name)
            if not isinstance(value, list) or not value:
                item_violations.append(f"Artifact metadata for `{label}` requires non-empty `{field_name}`.")
        if not dumped.get("evidence_refs") and not dumped.get("observation_refs"):
            item_violations.append(f"Artifact metadata for `{label}` requires `evidence_refs` or `observation_refs`.")
        raw_block_parameter_keys = code_blocks[label].get("parameter_keys")
        block_parameter_keys = (
            {str(key).strip() for key in raw_block_parameter_keys if isinstance(key, str) and str(key).strip()}
            if isinstance(raw_block_parameter_keys, list)
            else set()
        )
        item_violations.extend(
            _input_binding_violations(
                block_label=label,
                bindings=dumped.get("input_bindings"),
                declared_parameter_keys=declared_parameter_keys,
                block_parameter_keys=block_parameter_keys,
                scout_trajectory=scout_trajectory or [],
            )
        )
        item_violations.extend(
            _code_artifact_metadata_shape_errors(
                label,
                dumped,
                reject_unfilled_goal_value_paths=False,
            )
        )
        block_code = str(code_blocks[label].get("code") or "")
        return_shape_error = _extraction_return_shape_error(
            label,
            dumped,
            block_code,
            require_declared_output=False,
        )
        if return_shape_error is not None:
            item_violations.append(return_shape_error)
        schema_conformance_error = _extraction_schema_conformance_error(label, dumped, block_code)
        if schema_conformance_error is not None:
            item_violations.append(schema_conformance_error)
        schema_incompatibility = _extraction_schema_incompatibility(
            label,
            dumped,
            block_code,
            verified_runtime_output_paths=(
                verified_runtime_output_paths_by_label.get(label) if verified_runtime_output_paths_by_label else None
            ),
        )
        if schema_incompatibility is not None:
            schema_incompatibilities.append(schema_incompatibility)
            item_violations.append(render_schema_incompatibility_agent_steer(schema_incompatibility))
        descriptor_leak = _download_descriptor_leak_finding(label, block_code)
        if descriptor_leak is not None:
            item_violations.append(descriptor_leak)
        if item_violations:
            violations.extend(item_violations)
            offending_labels.append(label)
            continue
        normalized[label] = dumped
    if violations:
        return CodeArtifactNormalization(
            normalized,
            _format_code_artifact_violations(violations),
            violations,
            offending_labels,
            schema_incompatibilities,
        )
    return CodeArtifactNormalization(normalized, None, [], [], [])


def _input_binding_violations(
    *,
    block_label: str,
    bindings: object,
    declared_parameter_keys: set[str],
    block_parameter_keys: set[str],
    scout_trajectory: Sequence[Mapping[str, Any]],
) -> list[str]:
    """Validate model-submitted identities exactly; never infer or repair a binding."""
    if not isinstance(bindings, list):
        return [f"Artifact metadata for `{block_label}` has malformed `input_bindings`."]
    # Carried entries are a prior turn's history seeded into the trajectory. Their identity
    # crosses so the model can read it, but the private value it names does not, so a binding
    # on one resolves to nothing at dispatch and the run reports success on a value nobody
    # demonstrated. Same-turn means same turn.
    ordinary_ids = {
        str(interaction.get("input_id") or "").strip()
        for interaction in scout_trajectory
        if str(interaction.get("input_id") or "").strip() and interaction.get("carried") is not True
    }
    credential_identities = {
        (
            str(interaction.get("credential_id") or "").strip(),
            str(interaction.get("credential_field") or "").strip(),
        )
        for interaction in scout_trajectory
        if str(interaction.get("credential_id") or "").strip()
        and str(interaction.get("credential_field") or "").strip()
    }
    violations: list[str] = []
    seen_parameter_keys: set[str] = set()
    for raw_binding in bindings:
        if not isinstance(raw_binding, Mapping):
            violations.append(f"Artifact metadata for `{block_label}` contains a malformed input binding.")
            continue
        parameter_key = str(raw_binding.get("parameter_key") or "").strip()
        input_id = str(raw_binding.get("input_id") or "").strip()
        credential_id = str(raw_binding.get("credential_id") or "").strip()
        credential_field = str(raw_binding.get("credential_field") or "").strip()
        has_ordinary_identity = bool(input_id)
        has_credential_identity = bool(credential_id or credential_field)
        if not parameter_key:
            violations.append(f"Artifact metadata for `{block_label}` has an input binding without `parameter_key`.")
            continue
        if parameter_key in seen_parameter_keys:
            violations.append(
                f"Artifact metadata for `{block_label}` binds parameter `{parameter_key}` more than once."
            )
        seen_parameter_keys.add(parameter_key)
        if parameter_key not in declared_parameter_keys:
            violations.append(
                f"Input binding parameter `{parameter_key}` for `{block_label}` is not declared in workflow parameters."
            )
        if parameter_key not in block_parameter_keys:
            violations.append(
                f"Input binding parameter `{parameter_key}` for `{block_label}` is not present in that block's parameter_keys."
            )
        if has_ordinary_identity == has_credential_identity:
            violations.append(
                f"Input binding for `{parameter_key}` must name exactly one input_id or credential identity."
            )
            continue
        if has_ordinary_identity and input_id not in ordinary_ids:
            violations.append(
                f"Input identity `{input_id}` for `{parameter_key}` is not present in same-turn scout facts."
            )
        if has_credential_identity:
            if not credential_id or not credential_field:
                violations.append(
                    f"Credential binding for `{parameter_key}` requires both credential_id and credential_field."
                )
            elif (credential_id, credential_field) not in credential_identities:
                violations.append(
                    f"Credential identity `{credential_id}` / `{credential_field}` for `{parameter_key}` is not present in same-turn scout facts."
                )
    return violations


def _artifact_mutable_rows(value: Any) -> list[dict[str, Any]]:
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def _requested_output_path_key(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    path = value.strip()
    if not path or path == "$":
        return None
    if path.startswith("$."):
        path = path[2:]
    elif path.startswith("$["):
        path = path[1:]
    if not path.startswith("output."):
        path = f"output.{path}"
    return path


def _metadata_requested_output_evidence_sources(
    code_artifact_metadata: object,
) -> dict[str, RequestedOutputEvidenceSource]:
    metadata = code_artifact_metadata if isinstance(code_artifact_metadata, Mapping) else {}
    sources: dict[str, RequestedOutputEvidenceSource] = {}
    for artifact in metadata.values():
        if not isinstance(artifact, Mapping):
            continue
        for criterion in _artifact_rows(artifact.get("completion_criteria")):
            if "requested_output_evidence_source" not in criterion:
                continue
            source = _coerce_requested_output_evidence_source(criterion.get("requested_output_evidence_source"))
            if source == "runtime_output":
                continue
            output_path = _requested_output_path_key(criterion.get("output_path"))
            if output_path:
                sources.setdefault(output_path, source)
    return sources


def _apply_code_artifact_requested_output_evidence_sources(ctx: AgentContext, code_artifact_metadata: object) -> None:
    sources = _metadata_requested_output_evidence_sources(code_artifact_metadata)
    if not sources:
        return
    policy = getattr(ctx, "request_policy", None)
    if policy is None:
        return
    criteria = getattr(policy, "completion_criteria", None)
    if not isinstance(criteria, list):
        return
    updated_criteria = []
    for criterion in criteria:
        output_path = _requested_output_path_key(getattr(criterion, "output_path", None))
        if output_path in sources:
            updated_criteria.append(replace(criterion, requested_output_evidence_source=sources[output_path]))
        else:
            updated_criteria.append(criterion)
    policy.completion_criteria = updated_criteria


def _code_artifact_metadata_items(raw_metadata: Any) -> list[Any]:
    if isinstance(raw_metadata, Mapping):
        items: list[Any] = []
        for block_label, value in raw_metadata.items():
            if isinstance(value, Mapping) and "block_label" not in value:
                items.append({"block_label": block_label, **value})
            else:
                items.append(value)
        return items
    if isinstance(raw_metadata, list):
        return raw_metadata
    return [raw_metadata]


def _workflow_yaml_code_blocks_by_label(workflow_yaml: str | None) -> dict[str, Mapping[str, Any]]:
    if workflow_yaml is None:
        return {}
    parsed = parse_workflow_yaml(workflow_yaml)
    if not isinstance(parsed, dict):
        return {}
    blocks: dict[str, Mapping[str, Any]] = {}
    for block in workflow_blocks(parsed):
        if _enum_or_string_name(block.get("block_type")) == BlockType.CODE.value:
            label = block.get("label")
            if isinstance(label, str) and label:
                blocks[label] = block
    return blocks


# Marks a declaration that a waiting draft brought along, apart from those that Ember makes in this turn.
_EARLIER_TURN_KEY = "earlier_turn"


def _promised_files(metadata: Mapping[str, Any]) -> dict[tuple[str, str], ContractCriterion]:
    return promises_by_file(contract_from_code_artifact_metadata(metadata))


def _earlier_promises(rows: Mapping[str, Any], stated: Collection[tuple[str, str]]) -> dict[str, dict[str, Any]]:
    """The rows as an earlier turn's declarations: only the file promises, and of these only the ``stated`` ones."""
    return {
        label: {
            "block_label": label,
            "completion_criteria": [{"id": file_id, "deliverable_kind": kind} for file_id, kind in files],
            _EARLIER_TURN_KEY: True,
        }
        for label, row in rows.items()
        if (files := [file for file in _promised_files({label: row}) if file in stated])
    }


def draft_declarations(metadata: object, workflow_yaml: str | None) -> dict[str, Any]:
    """The declarations of the draft's code blocks. If the text has a contract entry of its own, such as null, an
    earlier turn's declarations count only for the files that the entry names."""
    if not isinstance(metadata, dict):
        return {}
    labels = _workflow_yaml_code_blocks_by_label(workflow_yaml)
    stated = stated_promises(workflow_yaml)
    declarations: dict[str, Any] = {}
    for label, row in metadata.items():
        if label not in labels:
            continue
        if stated is not None and _EARLIER_TURN_KEY in row:
            declarations |= _earlier_promises({label: row}, stated)
        else:
            declarations[label] = row
    return declarations


def _workflow_yaml_block_types_by_label(workflow_yaml: str | None) -> dict[str, str]:
    if workflow_yaml is None:
        return {}
    parsed = parse_workflow_yaml(workflow_yaml)
    if not isinstance(parsed, dict):
        return {}
    return {
        block["label"]: normalize_ember_block_type_alias(_enum_or_string_name(block["block_type"]))
        for block in workflow_blocks(parsed)
        if isinstance(block.get("label"), str) and block["label"] and isinstance(block.get("block_type"), str)
    }


def _block_definition_changes(
    prior_yaml: str | None, accepted_yaml: str
) -> tuple[list[str], dict[str, dict[str, str]]]:
    prior = _workflow_yaml_block_types_by_label(prior_yaml)
    accepted = _workflow_yaml_block_types_by_label(accepted_yaml)
    dropped = sorted(label for label in prior if label not in accepted)
    type_changes = {
        label: {"from": prior_type, "to": accepted[label]}
        for label, prior_type in prior.items()
        if label in accepted and accepted[label] != prior_type
    }
    return dropped, type_changes


def _latest_draft_yaml(ctx: AgentContext) -> str | None:
    # Prefer the most-recent in-turn emission so cross-path flows (inline REPLACE_WORKFLOW
    # followed by update_workflow) compare against what the model saw, not the turn-start state.
    last_yaml = ctx.last_workflow_yaml
    return last_yaml if isinstance(last_yaml, str) and last_yaml else ctx.workflow_yaml


# Headroom under output_utils._RECENT_TOOL_OUTPUT_CHAR_CAP: a result past that cap is head-truncated,
# which would leave the model a sliced, unparseable JSON payload instead of code it can re-anchor on.
_MAX_STORED_CODE_CHARS = 30_000


def _withheld_labels_within(labels: list[str], budget: int) -> list[str]:
    for shown_count in range(len(labels), 0, -1):
        shown = labels[:shown_count]
        if shown_count < len(labels):
            shown = shown + [f"... and {len(labels) - shown_count} more"]
        if len(json.dumps(shown)) <= budget:
            return shown
    exhausted = [f"... and {len(labels)} more"]
    return exhausted if len(json.dumps(exhausted)) <= budget else []


def _changed_code_blocks(prior_yaml: str | None, accepted_yaml: str) -> dict[str, str]:
    """The accepted code per label whose code differs from the prior draft's."""
    prior = _workflow_yaml_code_blocks_by_label(prior_yaml)
    changed: dict[str, str] = {}
    for label, block in _workflow_yaml_code_blocks_by_label(accepted_yaml).items():
        code = block.get("code")
        prior_block = prior.get(label)
        if isinstance(code, str) and (prior_block is None or prior_block.get("code") != code):
            changed[label] = code
    return changed


_NON_EDIT_BLOCK_KEYS = frozenset({"label", "next_block_label", "loop_blocks", *CODE_BLOCK_NON_IDENTITY_KEYS})
_NO_DECLARED_DEFAULT = object()


def _declared_block_default(block_type: str | None, key: str) -> object:
    model = BLOCK_TYPE_MAP.get(block_type) if isinstance(block_type, str) else None
    field = model.model_fields.get(key) if model is not None else None
    if field is None or field.is_required():
        return _NO_DECLARED_DEFAULT
    return to_jsonable_python(field.get_default(call_default_factory=True))


def _comparable_blocks_by_label(workflow_yaml: str | None) -> dict[str, dict[str, Any]]:
    parsed = parse_workflow_yaml(workflow_yaml) if workflow_yaml else None
    if not isinstance(parsed, dict):
        return {}
    # Masked on both sides: a save restores stored secrets the model only ever saw masked.
    mask_workflow_definition_secrets(parsed.get("workflow_definition"))
    return {
        block["label"]: {
            key: value for key, value in strip_runtime_block_fields(block).items() if key not in _NON_EDIT_BLOCK_KEYS
        }
        for block in workflow_blocks(parsed)
        if isinstance(block.get("label"), str) and block["label"]
    }


def _labels_changed_between(prior_yaml: str | None, stored_yaml: str) -> list[str]:
    """Keys only the prior sets are ignored, so a write that only deletes a field is not named: the
    prior may be the full stored definition while the write is request-shaped."""
    prior = _comparable_blocks_by_label(prior_yaml)
    stored = _comparable_blocks_by_label(stored_yaml)
    changed = [
        label
        for label, block in stored.items()
        if label not in prior
        or any(
            value != prior[label].get(key, _declared_block_default(block.get("block_type"), key))
            for key, value in block.items()
        )
    ]
    return changed + [label for label in prior if label not in stored]


def display_block_label(ctx: AgentContext, label: str) -> str:
    # The context's own values go first because a context without a session is not in the shared registry.
    return sanitize_block_label_for_display(redacted_terminal_text(scrub_secrets_from_text(ctx, label)) or "")


SECRET_FIELD_REFUSAL_USER_SUMMARY = (
    "Ember did not save a change that would have written a value Skyvern keeps hidden (from a credential or "
    "secret used in this chat's test run) into the workflow."
)


def _describe_secret_field_locations(ctx: AgentContext, locations: list[SecretFieldLocation]) -> str:
    # Every part goes through display_block_label: a block label, input key or field name can be the value itself.
    described = []
    for location in locations:
        (kind, name), field_name = location
        field_text = f"field `{display_block_label(ctx, field_name)}`"
        if location == UNPARSED_TEXT_LOCATION:
            described.append("the workflow's text outside any field, such as a YAML comment")
        elif kind == "workflow":
            described.append(f"the workflow's {field_text}")
        else:
            noun = "input" if kind == "parameter" else "block"
            described.append(f"{noun} `{display_block_label(ctx, name)}` {field_text}")
    return "; ".join(described)


def _inline_secret_field_note(where: str | None) -> str:
    at = f" at {where}" if where else ""
    return (
        "Nothing in this reply was saved. It would have written a value Skyvern keeps hidden (from a credential or "
        f"secret used in this chat's test run){at}. You can type that text in the editor, or ask me to try again."
    )


def _credential_parameter_accessors() -> str:
    return ", ".join(
        f"`{accessor.replace('<key>', '<credential parameter key>')}`"
        for accessors in CREDENTIAL_CODE_ACCESSORS.values()
        for accessor in (*accessors.fields, accessors.otp)
        if accessor
    )


def secret_field_refusal(
    ctx: AgentContext, locations: list[SecretFieldLocation], *, path: Literal["tool", "inline"]
) -> AuthorTimeBlock:
    LOG.warning(
        "ember refused a save that newly writes a recorded secret value",
        workflow_permanent_id=ctx.workflow_permanent_id,
        organization_id=ctx.organization_id,
        location_count=len(locations),
        path=path,
    )
    where = _describe_secret_field_locations(ctx, locations)
    if path == "inline":
        error = _inline_secret_field_note(where)
        # The inline reply swaps a note naming a tool for a generic one, and a user's block label can name one.
        if contains_internal_machinery_leak(error):
            error = _inline_secret_field_note(None)
    else:
        error = (
            f"Nothing was saved. This save would newly write, at {where}, a value Skyvern keeps hidden because it "
            "came from a secret field of a credential or secret used in this chat's test run. Text the workflow "
            "already holds at the same block or input and field is never refused; a new, renamed or duplicated "
            "block or input counts as new text. Use the credential parameter instead of its literal value where the "
            "block supports one: in a `code` block, list its key in `parameter_keys` and read it as a Python name "
            f"({_credential_parameter_accessors()}), and in an `http_request` block write "
            "`{{ <credential parameter key>.password }}`; the run supplies the real value in both. A block that "
            "lists the credential parameter in `parameter_keys` can type its fields into a page, but a goal cannot "
            "show or compare the value. An email recipient, subject or body and an input default never resolve a "
            "credential reference; where the field cannot take one, leave that text out and tell the user they can "
            "type it in the editor."
        )
        if UNPARSED_TEXT_LOCATION in locations:
            error += " A YAML comment or anchor name can never hold the value; remove it from there."
    return AuthorTimeBlock(
        block_id=CREDENTIAL_SCOUT_BLOCK_ID, error=error, user_facing_summary=SECRET_FIELD_REFUSAL_USER_SUMMARY
    )


def display_labels_changed_between(ctx: AgentContext, prior_yaml: str | None, stored_yaml: str) -> list[str]:
    return [display_block_label(ctx, label) for label in _labels_changed_between(prior_yaml, stored_yaml)]


def record_edited_block_labels(ctx: EmberContext, prior_yaml: str | None, stored_yaml: str) -> None:
    labels = display_labels_changed_between(ctx, prior_yaml, stored_yaml)
    for label in labels:
        ctx.record_edited_block_label(label)
    # A settings or parameter edit names no block but still postdates any run dispatched before it.
    if not labels and parse_workflow_yaml(prior_yaml or "") != parse_workflow_yaml(stored_yaml):
        ctx.block_edits_recorded_this_turn += 1


def _advisory_labels_by_diagnostic(
    changed_code_blocks: Mapping[str, str], accepted_yaml: str
) -> dict[CodeBlockPreflightDiagnostic, list[str]]:
    """Labels per advisory diagnostic, computed from every changed block rather than the
    budget-truncated ``stored_code`` so an oversized block still gets its note."""
    contracts = code_block_available_contracts_by_label(accepted_yaml)
    labels_by_diagnostic: dict[CodeBlockPreflightDiagnostic, list[str]] = {}
    for label, code in sorted(changed_code_blocks.items()):
        contract = contracts.get(label)
        parameter_keys = contract.parameter_keys if contract is not None else ()
        for diagnostic in advisory_code_block_diagnostics(code, parameter_keys=parameter_keys):
            labels = labels_by_diagnostic.setdefault(diagnostic, [])
            if label not in labels:
                labels.append(label)
    return labels_by_diagnostic


async def _scanner_advisory_labels_by_message(
    changed_code_blocks: Mapping[str, str], organization_id: str | None
) -> dict[str, list[str]]:
    """Labels per scanner-advisory message; each scan is bounded and fail-open inside
    ``scanner_advisory_diagnostics``, so this never delays or fails the update."""
    labels_by_message: dict[str, list[str]] = {}
    for label, code in sorted(changed_code_blocks.items()):
        for diagnostic in await scanner_advisory_diagnostics(code, organization_id=organization_id):
            labels = labels_by_message.setdefault(diagnostic.message, [])
            if label not in labels:
                labels.append(label)
    return labels_by_message


def _accepted_code_delta(changed: Mapping[str, str]) -> tuple[dict[str, str], list[str]]:
    """Code blocks the accepted submission changed, as stored after server-side rewrites, paired
    with the labels that did not fit the budget so an omission is named rather than silent. A block
    the server did not rewrite is returned too, because the anchor has to survive context
    compaction and a payload that carried only rewrites would make its own absence ambiguous."""
    if not changed:
        return {}, []

    ordered = sorted(changed, key=lambda label: len(changed[label]))
    stored: dict[str, str] = {}
    for index, label in enumerate(ordered):
        candidate = {**stored, label: changed[label]}
        remaining = ordered[index + 1 :]
        if len(json.dumps(candidate)) + len(json.dumps(remaining)) > _MAX_STORED_CODE_CHARS:
            break
        stored = candidate
    withheld = [label for label in ordered if label not in stored]
    if not withheld:
        return stored, []
    return stored, _withheld_labels_within(withheld, _MAX_STORED_CODE_CHARS - len(json.dumps(stored)))


def _code_block_safety_errors(workflow_yaml: str | None, prior_yaml: str | None) -> list[str | CodeBlockSecurityError]:
    """Run the sandbox's static safety rule on new/changed code blocks before any run.

    Label-scoped diff so legacy code blocks the model did not touch cannot wedge
    every subsequent update."""
    prior_blocks = _workflow_yaml_code_blocks_by_label(prior_yaml)
    workflow_blocks_by_label = _workflow_yaml_code_blocks_by_label(workflow_yaml)
    errors: list[str | CodeBlockSecurityError] = []
    for label, block in workflow_blocks_by_label.items():
        code = str(block.get("code") or "")
        if not code.strip():
            continue
        prior_block = prior_blocks.get(label)
        parameter_keys = _code_block_parameter_keys(block)
        if (
            prior_block is not None
            and str(prior_block.get("code") or "") == code
            and _code_block_parameter_keys(prior_block) == parameter_keys
        ):
            continue
        try:
            ast.parse(code)
        except SyntaxError as exc:
            errors.append(f"Code block `{label}` is not valid Python: {exc}")
            continue
        try:
            CodeBlock.is_safe_code(code)
        except SyntaxError as exc:
            errors.append(f"Code block `{label}` is not valid Python: {exc}")
            continue
        except InsecureCodeDetected as exc:
            errors.append(
                f"Code block `{label}` failed the sandbox safety check: {exc}. Rewrite without import "
                "statements, dunder access, or private attributes; the sandbox provides `page`, declared "
                "code-block parameter keys, `json`, `re`, `html`, `asyncio.sleep`, and its explicit safe helper "
                "namespace."
            )
        errors.extend(author_time_code_security_errors(label=label, code=code))
    return errors


def _human_facing_code_safety_errors(errors: list[str | CodeBlockSecurityError]) -> list[str | CodeBlockSecurityError]:
    preflight_reason_codes = {
        reason_code for error in errors if (reason_code := _generated_code_preflight_reason_code(error)) is not None
    }
    if not preflight_reason_codes:
        return errors
    return [
        error
        for error in errors
        if not isinstance(error, CodeBlockSecurityError) or error.reason_code not in preflight_reason_codes
    ]


def _generated_code_preflight_reason_code(error: str | CodeBlockSecurityError) -> str | None:
    if isinstance(error, CodeBlockSecurityError):
        return None
    marker = "failed the generated-code preflight check: "
    if marker not in error:
        return None
    detail = error.split(marker, 1)[1]
    reason_code = detail.split(":", 1)[0]
    if not reason_code.startswith("AUTHOR_PAGE_"):
        return None
    return reason_code


def _clear_code_authoring_repair_context(ctx: AgentContext) -> None:
    ctx.last_code_authoring_repair_context = None


def _record_author_time_reject_outcome(
    ctx: AgentContext,
    *,
    reason_code: BuildTestOutcomeReasonCode,
    summary: str,
    structural_payload: Mapping[str, object] | None = None,
    authored_structure_signature: str | None = None,
    block_labels: list[str] | None = None,
    missing_requested_output_facts: list[dict[str, object]] | None = None,
    code_safety_rejection_facts: list[CodeSafetyRejectionFact] | None = None,
) -> None:
    record_build_test_outcome(
        ctx,
        _build_author_time_reject_outcome(
            ctx,
            reason_code=reason_code,
            summary=summary,
            structural_payload=structural_payload,
            authored_structure_signature=authored_structure_signature,
            block_labels=block_labels,
            missing_requested_output_facts=missing_requested_output_facts,
            code_safety_rejection_facts=code_safety_rejection_facts,
        ),
    )


def _build_author_time_reject_outcome(
    ctx: AgentContext,
    *,
    reason_code: BuildTestOutcomeReasonCode,
    summary: str,
    structural_payload: Mapping[str, object] | None = None,
    authored_structure_signature: str | None = None,
    block_labels: list[str] | None = None,
    missing_requested_output_facts: list[dict[str, object]] | None = None,
    code_safety_rejection_facts: list[CodeSafetyRejectionFact] | None = None,
) -> RecordedBuildTestOutcome:
    prior_outcome = ctx.latest_recorded_build_test_outcome
    observed_page_value_excerpt = (
        prior_outcome.observed_page_value_excerpt if isinstance(prior_outcome, RecordedBuildTestOutcome) else ""
    )
    return recorded_outcome_from_author_time_reject(
        reason_code=reason_code,
        block_labels=block_labels or [],
        structural_payload=structural_payload,
        authored_structure_signature=authored_structure_signature,
        observed_evidence_summary=summary,
        observed_page_value_excerpt=observed_page_value_excerpt,
        missing_requested_output_facts=missing_requested_output_facts or [],
        code_safety_rejection_facts=code_safety_rejection_facts or [],
    )


def _code_safety_rejection_facts(
    errors: list[str | CodeBlockSecurityError],
    *,
    submission_ref: str | None,
) -> list[CodeSafetyRejectionFact]:
    facts: list[CodeSafetyRejectionFact] = []
    for error in errors:
        if isinstance(error, CodeBlockSecurityError):
            facts.append(
                CodeSafetyRejectionFact(
                    block_label=error.block_label,
                    reason_code=error.reason_code,
                    surface=error.surface,
                    submission_ref=submission_ref or "",
                )
            )
    return facts


def _code_safety_reject_payload(facts: list[CodeSafetyRejectionFact]) -> dict[str, list[dict[str, str]]] | None:
    if not facts:
        return None
    return {
        "code_safety_errors": [
            {
                "block_label": fact.block_label,
                "reason_code": fact.reason_code,
                "surface": fact.surface,
            }
            for fact in facts
        ]
    }


def _metadata_item_extraction_schema_paths(item: Mapping[str, Any]) -> set[str]:
    for field_name in ("claimed_outcomes", "terminal_verifier_expectations"):
        for row in _artifact_rows(item.get(field_name)):
            schema = _parse_extraction_schema(row.get("extraction_schema"))
            if schema is not None:
                return _schema_property_paths(schema)
    return set()


def _schema_property_roots(schema: Mapping[str, object]) -> set[str]:
    properties = schema.get("properties")
    if isinstance(properties, Mapping):
        return {str(key) for key in properties if str(key)}
    items = schema.get("items")
    if isinstance(items, Mapping):
        return _schema_property_roots(items)
    return set()


def _schema_property_paths(schema: Mapping[str, object], *, prefix: str = "") -> set[str]:
    properties = schema.get("properties")
    if isinstance(properties, Mapping):
        paths: set[str] = set()
        for raw_key, child in properties.items():
            key = str(raw_key).strip()
            if not key:
                continue
            path = f"{prefix}.{key}" if prefix else key
            paths.add(path)
            if isinstance(child, Mapping):
                paths.update(_schema_property_paths(child, prefix=path))
        return paths
    items = schema.get("items")
    if isinstance(items, Mapping):
        array_prefix = f"{prefix}[]" if prefix else ""
        return _schema_property_paths(items, prefix=array_prefix)
    return set()


def _requested_output_child_paths(ctx: AgentContext) -> set[str]:
    if not _ember_authoring_capability(ctx).code_blocks:
        return set()
    paths: set[str] = set()
    # Criteria at this seam are polymorphic (typed CompletionCriterion plus lighter duck-typed
    # shapes), so read fields via getattr — a non-model criterion must still contribute its path.
    for criterion in _active_completion_criteria(ctx):
        if isinstance(criterion, CompletionCriterion) and _is_judgment_boolean_criterion(criterion):
            continue
        if isinstance(criterion, CompletionCriterion) and criterion.antecedent_family == "blocker":
            continue
        if getattr(criterion, "level", None) == "definition":
            continue
        if getattr(criterion, "method_mandated", False):
            continue
        if getattr(criterion, "kind", None) == "validation_classification":
            continue
        if getattr(criterion, "mint_degrade", None) is not None:
            continue
        if getattr(criterion, "requested_output_path_mint_source", None) in REQUESTED_OUTPUT_PATH_MINT_SOURCES:
            continue
        path = _canonical_requested_output_path(getattr(criterion, "output_path", None))
        if path and _output_path_has_child(path):
            paths.add(path)
    return paths


def _contingent_antecedent_child_paths(ctx: AgentContext) -> set[str]:
    if not _ember_authoring_capability(ctx).code_blocks:
        return set()
    paths: set[str] = set()
    for criterion in _active_completion_criteria(ctx):
        if not isinstance(criterion, CompletionCriterion):
            continue
        if criterion.mint_degrade is not None:
            continue
        if criterion.level == "definition" and not (
            criterion.output_path and _is_judgment_boolean_criterion(criterion)
        ):
            continue
        raw_paths = [criterion.contingent_antecedent_output_path]
        if criterion.antecedent_family == "blocker":
            raw_paths.append(criterion.output_path)
        for raw_path in raw_paths:
            path = _canonical_requested_output_path(raw_path)
            if path and _output_path_has_child(path):
                paths.add(path)
    return paths


def _active_completion_criteria(ctx: AgentContext) -> list[CompletionCriterion]:
    request_policy = ctx.request_policy
    if request_policy is None:
        return []
    return request_policy.graded_completion_criteria()


def _judgment_output_paths(ctx: AgentContext) -> set[str]:
    # Judgment-boolean paths are dropped from the producer's static-bind set, not moved to the
    # declaration lane; declaring one would fabricate a None where the run's own judgment belongs. The
    # requested-output gate reads the completion criteria directly rather than this bind set, so dropping
    # cannot pin it open.
    paths: set[str] = set()
    for criterion in _active_completion_criteria(ctx):
        if not isinstance(criterion, CompletionCriterion):
            continue
        if not _is_judgment_boolean_criterion(criterion):
            continue
        path = _canonical_requested_output_path(criterion.output_path)
        if path and _output_path_has_child(path):
            paths.add(path)
    return paths


def _canonical_requested_output_path(value: object) -> str:
    if not isinstance(value, str):
        return ""
    path = value.strip()
    if path == "$":
        return ""
    if path.startswith("$."):
        path = path[2:]
    elif path.startswith("$["):
        path = path[1:]
    path = path.replace("[*]", "[]")
    path = re.sub(r"\[\d+\]", "[]", path)
    return ".".join(part for part in path.split(".") if part)


def _required_child_output_paths_for_authoring(ctx: AgentContext) -> tuple[set[str], str, str]:
    return (
        _requested_output_child_paths(ctx),
        "requested_output_contract",
        "requested_output_contract_missing_output_coverage",
    )


_DECLARATION_REQUIRED_VALUE_STATUS = "declaration_required_default_none"


def _missing_requested_output_facts(
    paths: Iterable[str],
    *,
    reason_code: str,
    declaration_paths: set[str] | None = None,
) -> list[dict[str, object]]:
    declaration_paths = declaration_paths or set()
    return [
        {
            "output_path": path,
            "output_root": _output_path_root(path),
            "reason_code": reason_code,
            "value_status": (_DECLARATION_REQUIRED_VALUE_STATUS if path in declaration_paths else "no_typed_value"),
        }
        for path in sorted(paths)
    ]


def _single_repair_block_label(block_labels: list[str]) -> str:
    labels = [str(label).strip() for label in block_labels if str(label).strip()]
    return labels[0] if len(labels) == 1 else ""


def _normalized_repair_paths(paths: Iterable[str]) -> list[str]:
    return sorted(dict.fromkeys(str(path).strip() for path in paths if str(path).strip()))


def _declaration_repair_sentence(declaration_paths: Iterable[str]) -> str:
    declaration_text = ", ".join(_normalized_repair_paths(declaration_paths))
    if not declaration_text:
        return ""
    return (
        f" Declare {declaration_text} in the extraction_schema and the returned structure with value None "
        "unless the run actually hits that condition; never source it from the page."
    )


def _metadata_repair_contract(
    *,
    block_labels: list[str],
    required_paths: Iterable[str],
    source: str,
    reason_code: str,
    declaration_paths: Iterable[str] = (),
) -> dict[str, object] | None:
    goal_paths = _normalized_repair_paths(required_paths)
    union_paths = sorted(dict.fromkeys([*goal_paths, *_normalized_repair_paths(declaration_paths)]))
    block_label = _single_repair_block_label(block_labels)
    if not union_paths or not block_label:
        return None
    return {
        "block_label": block_label,
        "required_goal_value_paths": goal_paths,
        "required_extraction_schema_paths": union_paths,
        "required_code_return_paths": union_paths,
        "source": source,
        "reason_code": reason_code,
    }


def _metadata_output_repair_context(
    *,
    block_labels: list[str],
    required_paths: Iterable[str],
    coverage_reason_code: str,
    source: str,
    summary: str,
    declaration_paths: Iterable[str] = (),
) -> CodeAuthoringRepairContext | None:
    goal_paths = _normalized_repair_paths(required_paths)
    declaration = _normalized_repair_paths(declaration_paths)
    union_paths = sorted(dict.fromkeys([*goal_paths, *declaration]))
    block_label = _single_repair_block_label(block_labels)
    if not union_paths or not block_label:
        return None
    path_text = ", ".join(union_paths)
    return CodeAuthoringRepairContext(
        block_label=block_label,
        reason_code="metadata_reject",
        runtime_failure_class=coverage_reason_code,
        runtime_failure_reason=summary,
        required_goal_value_paths=goal_paths,
        required_extraction_schema_paths=union_paths,
        required_code_return_paths=union_paths,
        metadata_contract_source=source,
        metadata_contract_reason_code=coverage_reason_code,
        repair_instruction=(
            "Declare code_artifact_metadata goal_value_paths and extraction_schema for required output paths "
            f"{path_text}, and make the code return those paths." + _declaration_repair_sentence(declaration)
        ),
    )


_METADATA_CONTRACT_REQUIRED_BEFORE_RUN_REASON_CODE = "metadata_contract_required_before_run"
_OUTPUT_CONTRACT_REJECT_REASON_CODE = "output_contract_required"
_OUTPUT_CONTRACT_VALUE_REQUIRED_REASON_CODE = "value_bearing_output_required"
_OUTPUT_CONTRACT_UNDECLARED_SENTINEL_PATH = "output"
_VALUE_BEARING_ROOT_GUIDANCE_PATH = "output"
_VALUE_BEARING_PREARM_FINGERPRINT_PREFIX = "value-bearing:prearm:"
_VALUE_BEARING_GUIDANCE_FINGERPRINT_PREFIX = "value-bearing:guidance:"


@dataclass(frozen=True)
class _OutputContractEvaluation:
    block_label: str
    required_paths: set[str]
    observation_paths: set[str]
    declaration_paths: set[str]
    source: str
    reason_code: str
    missing_metadata_paths: list[str]
    missing_schema_paths: list[str]
    missing_return_paths: list[str]
    shape_violations: list[str]
    canonical_signature: str
    payload: dict[str, Any]
    repair_context: CodeAuthoringRepairContext | None

    @property
    def has_deficiencies(self) -> bool:
        return bool(
            self.missing_metadata_paths
            or self.missing_schema_paths
            or self.missing_return_paths
            or self.shape_violations
        )


@dataclass(frozen=True)
class _RuntimeOutputRepairContract:
    required_paths: set[str]
    facts: list[dict[str, Any]]
    workflow_run_id: str
    owner_labels: list[str]
    owner_labels_by_path: dict[str, list[str]]
    source: str = "runtime_output_repair"
    reason_code: str = "runtime_output_repair_required"


def _metadata_contract_required_paths(paths: Iterable[str]) -> set[str]:
    return {
        path
        for raw_path in paths
        for path in [_canonical_requested_output_path(str(raw_path))]
        if path and _output_path_has_child(path)
    }


def _path_segments(path: str) -> list[tuple[str, bool]]:
    segments: list[tuple[str, bool]] = []
    for raw_part in path.split("."):
        part = raw_part.strip()
        if not part:
            continue
        is_array = part.endswith("[]")
        name = part[:-2] if is_array else part
        if not is_array and "[]" in name:
            name = name.replace("[]", "")
            is_array = True
        if name:
            segments.append((name, is_array))
    return segments


def code_artifact_metadata_block_labels(raw_metadata: object) -> set[str]:
    """Block labels the submission claims to have authored a code artifact for, read from the raw rows:
    a row normalization later drops for an unrelated field still names the block the model rebuilt."""
    labels: set[str] = set()
    for raw_item in _code_artifact_metadata_items(raw_metadata):
        item = _raw_metadata_item_mapping(raw_item)
        if item is None:
            continue
        label = str(item.get("block_label") or "").strip()
        if label:
            labels.add(label)
    return labels


def code_artifact_metadata_declared_goals(raw_metadata: object) -> dict[str, str]:
    """Non-empty declared goals by block label, read from the raw rows whether or not normalization accepts them."""
    goals: dict[str, str] = {}
    for raw_item in _code_artifact_metadata_items(raw_metadata):
        item = _raw_metadata_item_mapping(raw_item)
        if item is None:
            continue
        label = str(item.get("block_label") or "").strip()
        goal = item.get("declared_goal")
        if label and isinstance(goal, str) and goal.strip():
            goals.setdefault(label, goal.strip())
    return goals


def _metadata_item_for_block_label(raw_metadata: object, block_label: str) -> Mapping[str, Any] | None:
    for raw_item in _code_artifact_metadata_items(raw_metadata):
        item = _raw_metadata_item_mapping(raw_item)
        if item is None:
            continue
        if str(item.get("block_label") or "").strip() == block_label:
            return item
    return None


def _metadata_has_mapping_item(raw_metadata: object) -> bool:
    return any(_raw_metadata_item_mapping(item) is not None for item in _code_artifact_metadata_items(raw_metadata))


def _goal_paths_rooted_as_the_code_returns_them(required_paths: set[str], code: str) -> set[str]:
    """Goal paths named the way ``code`` names them.

    A goal path is written in the block's own namespace while a plan-derived extraction returns the
    requested-output namespace, so one calls the value `visitors` and the other
    `output.visitors`; compared raw, a value the code returns reads as absent. Re-rooting is applied
    only where it is what the code actually returns, so a block returning a bare mapping keeps naming
    its keys bare.
    """
    if not required_paths:
        return required_paths
    produced = _code_block_produced_output_paths(code)
    return {
        f"output.{path}" if path not in produced and f"output.{path}" in produced else path for path in required_paths
    }


def _metadata_item_goal_value_paths(item: Mapping[str, Any] | None) -> set[str]:
    if item is None:
        return set()
    paths: set[str] = set()
    for field_name in ("claimed_outcomes", "terminal_verifier_expectations"):
        for row in _artifact_rows(item.get(field_name)):
            paths.update(
                path
                for raw_path in _artifact_goal_value_paths(row.get("goal_value_paths"))
                for path in [_canonical_requested_output_path(raw_path)]
                if path
            )
    return paths


def _metadata_item_effective_schema_text(item: Mapping[str, Any] | None, required_paths: set[str]) -> str:
    if item is None or not required_paths:
        return ""
    for field_name in ("claimed_outcomes", "terminal_verifier_expectations"):
        for row in _artifact_rows(item.get(field_name)):
            schema_text = row.get("extraction_schema")
            schema = _parse_extraction_schema(schema_text)
            if schema is not None:
                return str(schema_text or "").strip() if required_paths <= _schema_property_paths(schema) else ""
    return ""


def _active_metadata_repair_block_label(ctx: AgentContext) -> str:
    repair_context = getattr(ctx, "last_code_authoring_repair_context", None)
    if not isinstance(repair_context, CodeAuthoringRepairContext):
        return ""
    if repair_context.reason_code != "metadata_reject":
        return ""
    return str(repair_context.block_label or "").strip()


def _output_metadata_owner_labels(
    ctx: AgentContext,
    workflow_yaml: str,
    raw_code_artifact_metadata: object,
    required_paths: set[str],
) -> list[str]:
    if not required_paths:
        return []
    code_blocks = _workflow_yaml_code_blocks_by_label(workflow_yaml)
    owners: set[str] = set()
    for raw_item in _code_artifact_metadata_items(raw_code_artifact_metadata):
        item = _raw_metadata_item_mapping(raw_item)
        if item is None:
            continue
        label = str(item.get("block_label") or "").strip()
        if label in code_blocks and required_paths <= _metadata_item_goal_value_paths(item):
            owners.add(label)
    repair_label = _active_metadata_repair_block_label(ctx)
    if repair_label in code_blocks:
        owners.add(repair_label)
    for label, block in code_blocks.items():
        if required_paths <= _code_block_produced_output_paths(str(block.get("code") or "")):
            owners.add(label)
    return sorted(owners)


def _target_output_contract_block_label(
    ctx: AgentContext,
    workflow_yaml: str,
    raw_code_artifact_metadata: object,
    required_paths: set[str],
) -> tuple[str, list[str]]:
    runtime_contract = _runtime_output_repair_contract_from_recorded_outcome(ctx)
    if runtime_contract is not None:
        code_blocks = _workflow_yaml_code_blocks_by_label(workflow_yaml)
        runtime_owner_labels: set[str] = set()
        missing_owner = False
        ambiguous_owner = False
        for path in sorted(runtime_contract.required_paths):
            raw_path_owners = sorted(runtime_contract.owner_labels_by_path.get(path, []))
            path_owner_labels = sorted(label for label in raw_path_owners if label in code_blocks)
            # Ambiguity is judged before filtering: dropping stale labels must not resolve a
            # contested path down to a lone survivor.
            if len(raw_path_owners) > 1:
                ambiguous_owner = True
                runtime_owner_labels.update(path_owner_labels)
                continue
            if len(path_owner_labels) != 1:
                missing_owner = missing_owner or not path_owner_labels
                runtime_owner_labels.update(path_owner_labels)
                continue
            runtime_owner_labels.add(path_owner_labels[0])
        if missing_owner:
            return "", []
        current_owner_labels = sorted(runtime_owner_labels)
        if ambiguous_owner:
            return "", current_owner_labels
        if len(current_owner_labels) == 1:
            return current_owner_labels[0], current_owner_labels
        return "", current_owner_labels
    owner_labels = _output_metadata_owner_labels(ctx, workflow_yaml, raw_code_artifact_metadata, required_paths)
    if len(owner_labels) == 1:
        return owner_labels[0], owner_labels
    return "", owner_labels


def _runtime_output_repair_contract_from_recorded_outcome(ctx: AgentContext) -> _RuntimeOutputRepairContract | None:
    outcome = getattr(ctx, "latest_recorded_build_test_outcome", None)
    if not isinstance(outcome, RecordedBuildTestOutcome):
        return None
    if not (
        outcome.is_authoritative
        and outcome.phase == "persisted_block_run"
        and outcome.reason_code == "no_meaningful_output"
        and outcome.workflow_run_id
    ):
        return None
    facts: list[dict[str, Any]] = []
    required_paths: set[str] = set()
    owner_labels: set[str] = set()
    owner_labels_by_path: dict[str, set[str]] = {}
    for raw_fact in outcome.runtime_output_repair_facts:
        if not isinstance(raw_fact, Mapping):
            return None
        if str(raw_fact.get("workflow_run_id") or "").strip() != outcome.workflow_run_id:
            return None
        path = _canonical_requested_output_path(str(raw_fact.get("output_path") or ""))
        if not path or not _output_path_has_child(path):
            return None
        fact = dict(raw_fact)
        fact["output_path"] = path
        fact["output_root"] = _output_path_root(path)
        path_owner_labels = owner_labels_by_path.setdefault(path, set())
        raw_owner_labels = fact.get("owner_labels")
        if isinstance(raw_owner_labels, list):
            path_owner_labels.update(str(label).strip() for label in raw_owner_labels if str(label).strip())
        label = str(fact.get("block_label") or "").strip()
        if label:
            path_owner_labels.add(label)
        owner_labels.update(path_owner_labels)
        required_paths.add(path)
        facts.append(fact)
    if not facts or not required_paths:
        return None
    return _RuntimeOutputRepairContract(
        required_paths=required_paths,
        facts=sorted(facts, key=lambda item: str(item.get("output_path") or "")),
        workflow_run_id=outcome.workflow_run_id,
        owner_labels=sorted(owner_labels),
        owner_labels_by_path={path: sorted(labels) for path, labels in sorted(owner_labels_by_path.items())},
    )


class _OutputContractLiveness(StrEnum):
    ABSENT = "absent"
    VALUE_REQUIRED = "value_required"
    DEGRADED_EMPTY = "degraded_empty"


@dataclass(frozen=True)
class _DegradedRequestSlotDiagnostic:
    request_slot_id: str
    floor_rekeyed_from_path: str
    pinability: str
    mint_disposition: str
    mint_degrade: str
    request_slot_failure_kind: str

    @property
    def identity(self) -> tuple[str, str]:
        return self.request_slot_id, self.floor_rekeyed_from_path

    def to_payload(self) -> dict[str, str]:
        return {
            "request_slot_id": self.request_slot_id,
            "floor_rekeyed_from_path": self.floor_rekeyed_from_path,
            "pinability": self.pinability,
            "mint_disposition": self.mint_disposition,
            "mint_degrade": self.mint_degrade,
            "request_slot_failure_kind": self.request_slot_failure_kind,
        }


@dataclass(frozen=True)
class _OutputContractRequiredPaths:
    """Two-lane contract: observation paths must be sourced from the page/run; declaration paths
    must only be declared in the returned structure (None when the contingency never fires)."""

    observation_paths: set[str]
    declaration_paths: set[str]
    source: str
    reason_code: str
    degraded_request_slots: tuple[_DegradedRequestSlotDiagnostic, ...] = ()

    @property
    def union(self) -> set[str]:
        return self.observation_paths | self.declaration_paths

    @property
    def liveness(self) -> _OutputContractLiveness:
        if self.observation_paths:
            return _OutputContractLiveness.VALUE_REQUIRED
        if self.degraded_request_slots:
            return _OutputContractLiveness.DEGRADED_EMPTY
        return _OutputContractLiveness.ABSENT


def _value_bearing_directive_paths(contract: _OutputContractRequiredPaths) -> set[str]:
    if not contract.observation_paths and (
        contract.declaration_paths or contract.liveness is _OutputContractLiveness.DEGRADED_EMPTY
    ):
        return {_VALUE_BEARING_ROOT_GUIDANCE_PATH}
    if contract.union:
        return set(contract.union)
    return set()


def _degraded_request_slot_diagnostics(ctx: AgentContext) -> tuple[_DegradedRequestSlotDiagnostic, ...]:
    diagnostics: list[_DegradedRequestSlotDiagnostic] = []
    request_policy = ctx.request_policy
    request_slot_failure_kind = request_policy.request_slot_failure_kind if request_policy is not None else None
    for criterion in _active_completion_criteria(ctx):
        if not isinstance(criterion, CompletionCriterion):
            continue
        if not (criterion.mint_disposition == "degraded" or criterion.mint_degrade is not None):
            continue
        if not criterion.request_slot_id and request_slot_failure_kind is None:
            continue
        diagnostics.append(
            _DegradedRequestSlotDiagnostic(
                request_slot_id=criterion.request_slot_id or "",
                floor_rekeyed_from_path=_canonical_requested_output_path(criterion.floor_rekeyed_from_path),
                pinability=str(criterion.pinability or ""),
                mint_disposition=criterion.mint_disposition,
                mint_degrade=str(criterion.mint_degrade or ""),
                request_slot_failure_kind=request_slot_failure_kind or "",
            )
        )
    return tuple(sorted(diagnostics, key=lambda item: item.identity))


def _output_contract_signature(
    *,
    ctx: AgentContext | None = None,
    scope_key: str = "",
    required_paths: set[str],
) -> str:
    """Stable output-safety identity that does not select or rewrite an author-owned block."""
    request_slot_identity = (
        tuple(diagnostic.identity for diagnostic in _degraded_request_slot_diagnostics(ctx)) if ctx is not None else ()
    )
    payload = {
        "scope": scope_key,
        "required_paths": sorted(required_paths),
        "request_slot_identity": sorted(request_slot_identity),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


def _runtime_output_contract_signature(runtime_contract: _RuntimeOutputRepairContract | None) -> str:
    if runtime_contract is None:
        return ""
    payload = {
        "workflow_run_id": runtime_contract.workflow_run_id,
        "required_paths": sorted(runtime_contract.required_paths),
        "owner_labels": runtime_contract.owner_labels,
        "owner_labels_by_path": runtime_contract.owner_labels_by_path,
        "facts": runtime_contract.facts,
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def _output_contract_required_paths_source(ctx: AgentContext) -> _OutputContractRequiredPaths:
    runtime_contract = _runtime_output_repair_contract_from_recorded_outcome(ctx)
    antecedent_paths = _contingent_antecedent_child_paths(ctx)
    degraded_request_slots = _degraded_request_slot_diagnostics(ctx)
    if runtime_contract is not None:
        runtime_observation_paths = runtime_contract.required_paths - _judgment_output_paths(ctx)
        return _OutputContractRequiredPaths(
            observation_paths=runtime_observation_paths,
            declaration_paths=antecedent_paths - runtime_observation_paths,
            source=runtime_contract.source,
            reason_code=runtime_contract.reason_code,
            degraded_request_slots=degraded_request_slots,
        )
    observation_paths, source, reason_code = _required_child_output_paths_for_authoring(ctx)
    observation_paths = observation_paths - _judgment_output_paths(ctx)
    repair_context = getattr(ctx, "last_code_authoring_repair_context", None)
    if (
        not observation_paths
        and isinstance(repair_context, CodeAuthoringRepairContext)
        and repair_context.reason_code == "metadata_reject"
    ):
        goal_paths = _metadata_contract_required_paths(repair_context.required_goal_value_paths)
        rehydrated = _metadata_contract_required_paths(
            [
                *repair_context.required_goal_value_paths,
                *repair_context.required_extraction_schema_paths,
                *repair_context.required_code_return_paths,
            ]
        )
        rehydrated -= _judgment_output_paths(ctx)
        # An antecedent the repair contract carried only in schema/return roles stays in the
        # declaration lane on rehydration; the goal role is the observation-lane record.
        observation_paths = rehydrated - (antecedent_paths - goal_paths)
        source = str(repair_context.metadata_contract_source or "").strip() or "metadata_reject"
        reason_code = (
            str(repair_context.metadata_contract_reason_code or "").strip()
            or str(repair_context.runtime_failure_class or "").strip()
            or "metadata_reject"
        )
    return _OutputContractRequiredPaths(
        observation_paths=observation_paths,
        declaration_paths=antecedent_paths - observation_paths,
        source=source,
        reason_code=reason_code,
        degraded_request_slots=degraded_request_slots,
    )


def _declaration_envelope_paths(declaration_paths: set[str]) -> set[str]:
    return declaration_paths | {_output_path_root(path) for path in declaration_paths}


def _mutation_root_name(expression: ast.expr) -> str:
    node = expression
    while isinstance(node, (ast.Attribute, ast.Starred, ast.Subscript)):
        node = node.value
    return node.id if isinstance(node, ast.Name) else ""


def _statement_mutation_root_names(statement: ast.stmt) -> set[str]:
    """Every name the statement could rebind or mutate, walking any target shape to its root
    name; method receivers and call arguments count because the callee may write through them."""
    names: set[str] = set()
    for node in ast.walk(statement):
        if isinstance(node, (ast.Name, ast.Subscript, ast.Attribute)) and isinstance(node.ctx, (ast.Store, ast.Del)):
            if root := _mutation_root_name(node):
                names.add(root)
        elif isinstance(node, ast.ExceptHandler) and node.name:
            names.add(node.name)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            names.update((alias.asname or alias.name).split(".", 1)[0] for alias in node.names)
        elif isinstance(node, (ast.Global, ast.Nonlocal)):
            names.update(node.names)
        elif isinstance(node, ast.Call):
            receivers = [node.func.value] if isinstance(node.func, ast.Attribute) else []
            receivers.extend(node.args)
            receivers.extend(keyword.value for keyword in node.keywords)
            for receiver in receivers:
                if root := _mutation_root_name(receiver):
                    names.add(root)
        elif isinstance(node, (ast.Assign, ast.AnnAssign, ast.AugAssign)) and node.value is not None:
            # Assigning into a subscript/attribute target aliases the RHS object into that
            # container, so a later mutation through the container mutates the RHS too. Taint every
            # RHS name so the alias is not resolved to its pre-mutation value (over-taint is fail-open).
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(target, (ast.Subscript, ast.Attribute)) for target in targets):
                names.update(child.id for child in ast.walk(node.value) if isinstance(child, ast.Name))
    return names


def _top_level_static_assignments(tree: ast.Module) -> tuple[dict[str, ast.expr], set[str]]:
    """Only a single-name top-level assignment resolves statically; every other write or
    mutation shape marks its root name uncertain, and uncertain is terminal (fail-open).
    Mutating an alias mutates the aliased object, so the taint spreads to every name the
    marked assignment references."""
    assignments: dict[str, ast.expr] = {}
    uncertain_names: set[str] = set()

    def mark_uncertain(names: set[str]) -> None:
        pending = list(names)
        while pending:
            name = pending.pop()
            if name in uncertain_names:
                continue
            uncertain_names.add(name)
            assigned = assignments.pop(name, None)
            if assigned is not None:
                pending.extend(node.id for node in ast.walk(assigned) if isinstance(node, ast.Name))

    for node in tree.body:
        target_name = ""
        value: ast.expr | None = None
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            target_name, value = node.targets[0].id, node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
            target_name, value = node.target.id, node.value
        written = _statement_mutation_root_names(node)
        if not target_name or value is None:
            mark_uncertain(written)
            continue
        mark_uncertain(written - {target_name})
        if target_name in assignments or target_name in uncertain_names:
            mark_uncertain({target_name})
        else:
            assignments[target_name] = value
    return assignments, uncertain_names


def _resolve_static_expression(
    expression: ast.expr,
    assignments: Mapping[str, ast.expr],
    uncertain_names: set[str],
    seen_names: frozenset[str] = frozenset(),
) -> ast.expr | None:
    if isinstance(expression, ast.Await):
        return _resolve_static_expression(expression.value, assignments, uncertain_names, seen_names)
    if not isinstance(expression, ast.Name):
        return expression
    if expression.id in uncertain_names or expression.id in seen_names:
        return None
    assigned = assignments.get(expression.id)
    if assigned is None:
        return None
    return _resolve_static_expression(assigned, assignments, uncertain_names, seen_names | {expression.id})


_RootOutputEnvelopeState = Literal["proven", "absent", "unknown"]


def _root_output_expression_state(
    expression: ast.expr,
    assignments: Mapping[str, ast.expr],
    uncertain_names: set[str],
) -> _RootOutputEnvelopeState:
    resolved = _resolve_static_expression(expression, assignments, uncertain_names)
    if resolved is None:
        return "unknown"
    if not isinstance(resolved, ast.Dict):
        return "absent" if isinstance(resolved, (ast.Constant, ast.List, ast.Set, ast.Tuple)) else "unknown"
    literal_keys: list[str] = []
    for key in resolved.keys:
        if not isinstance(key, ast.Constant) or not isinstance(key.value, str):
            return "unknown"
        literal_keys.append(key.value)
    return "proven" if _VALUE_BEARING_ROOT_GUIDANCE_PATH in literal_keys else "absent"


def _root_output_envelope_state(code: str) -> _RootOutputEnvelopeState:
    try:
        tree = ast.parse(textwrap.dedent(code).strip() or "pass")
        return_nodes = [node for node in _iter_top_level_scope(tree.body) if isinstance(node, ast.Return)]
        if not return_nodes:
            return "absent"
        states: set[_RootOutputEnvelopeState] = set()
        for node in return_nodes:
            if node.value is None:
                states.add("absent")
                continue
            prior_body = [
                statement for statement in tree.body if (statement.end_lineno or statement.lineno) < node.lineno
            ]
            assignments, uncertain_names = _top_level_static_assignments(ast.Module(body=prior_body, type_ignores=[]))
            states.add(_root_output_expression_state(node.value, assignments, uncertain_names))
        if "absent" in states:
            return "absent"
        if "unknown" in states:
            return "unknown"
        return "proven"
    except (RecursionError, SyntaxError, ValueError):
        return "unknown"


_StaticOutputPathState = Literal["value", "empty", "absent", "unknown"]


def _static_leaf_value_state(expression: ast.expr) -> _StaticOutputPathState:
    if isinstance(expression, ast.Constant):
        if expression.value is None or (isinstance(expression.value, str) and not expression.value.strip()):
            return "empty"
        return "value"
    if isinstance(expression, (ast.List, ast.Tuple, ast.Set)):
        element_states = {_static_leaf_value_state(element) for element in expression.elts}
        return "value" if element_states & {"value", "unknown"} else "empty"
    if isinstance(expression, ast.Dict):
        value_states = {_static_leaf_value_state(value) for value in expression.values}
        return "value" if value_states & {"value", "unknown"} else "empty"
    return "unknown"


def _static_output_path_state(
    expression: ast.expr,
    segments: list[tuple[str, bool]],
    assignments: Mapping[str, ast.expr],
    uncertain_names: set[str],
) -> _StaticOutputPathState:
    resolved = _resolve_static_expression(expression, assignments, uncertain_names)
    if resolved is None:
        return "unknown"
    if not segments:
        return _static_leaf_value_state(resolved)
    key, is_array = segments[0]
    if not isinstance(resolved, ast.Dict):
        return "unknown"
    matching_values: list[ast.expr] = []
    dynamic_key = False
    dynamic_key_after_match = False
    for raw_key, value in zip(resolved.keys, resolved.values):
        if isinstance(raw_key, ast.Constant) and raw_key.value == key:
            matching_values.append(value)
            dynamic_key_after_match = False
        elif not isinstance(raw_key, ast.Constant) or not isinstance(raw_key.value, str):
            dynamic_key = True
            dynamic_key_after_match = bool(matching_values)
    if not matching_values:
        return "unknown" if dynamic_key else "absent"
    # A dynamic entry after the last matching literal can shadow it at runtime.
    if dynamic_key_after_match:
        return "unknown"
    value = matching_values[-1]
    remaining = segments[1:]
    if not is_array:
        return _static_output_path_state(value, remaining, assignments, uncertain_names)
    resolved_value = _resolve_static_expression(value, assignments, uncertain_names)
    if not isinstance(resolved_value, (ast.List, ast.Tuple, ast.Set)):
        return "unknown"
    if not resolved_value.elts:
        return "empty"
    if not remaining:
        return "value"
    states = [
        _static_output_path_state(element, remaining, assignments, uncertain_names) for element in resolved_value.elts
    ]
    if "value" in states:
        return "value"
    return "unknown" if "unknown" in states else "empty"


def _statically_lacks_value_bearing_observation_paths(code: str, observation_paths: set[str]) -> bool:
    if not observation_paths:
        return False
    try:
        tree = ast.parse(textwrap.dedent(code).strip() or "pass")
        return_expressions = [
            node.value
            for node in _iter_top_level_scope(tree.body)
            if isinstance(node, ast.Return) and node.value is not None
        ]
        if not return_expressions:
            return False
        assignments, uncertain_names = _top_level_static_assignments(tree)
        for expression in return_expressions:
            if not isinstance(_resolve_static_expression(expression, assignments, uncertain_names), ast.Dict):
                return False
            states = {
                _static_output_path_state(expression, _path_segments(path), assignments, uncertain_names)
                for path in observation_paths
            }
            if states & {"value", "unknown"}:
                return False
        return True
    except (RecursionError, SyntaxError, ValueError):
        return False


def _static_value_bearing_violations(code: str, observation_paths: set[str]) -> list[str]:
    if not _statically_lacks_value_bearing_observation_paths(code, observation_paths):
        return []
    return [
        "Unable to persist output contract: selected output extraction returns only statically "
        f"empty value(s) for required output path(s): {', '.join(sorted(observation_paths))}."
    ]


def _evaluate_output_contract_for_code_block(
    ctx: AgentContext,
    workflow_yaml: str,
    raw_code_artifact_metadata: object,
    *,
    enforce_value_bearing_liveness: bool = False,
) -> _OutputContractEvaluation | None:
    """Evaluate factual metadata, schema, and return-path coverage for an authored code block."""
    if not _ember_authoring_capability(ctx).code_blocks:
        return None
    runtime_contract = _runtime_output_repair_contract_from_recorded_outcome(ctx)
    contract = _output_contract_required_paths_source(ctx)
    required_paths = _value_bearing_directive_paths(contract) if enforce_value_bearing_liveness else set(contract.union)
    observation_paths = contract.observation_paths
    declaration_paths = contract.declaration_paths
    source = contract.source
    reason_code = contract.reason_code
    if not required_paths and contract.liveness is not _OutputContractLiveness.DEGRADED_EMPTY:
        return None
    effective_metadata = raw_code_artifact_metadata
    if not _metadata_has_mapping_item(effective_metadata):
        existing_metadata = getattr(ctx, "code_artifact_metadata", None)
        if _metadata_has_mapping_item(existing_metadata):
            effective_metadata = existing_metadata
    block_label, owner_labels = _target_output_contract_block_label(
        ctx,
        workflow_yaml,
        effective_metadata,
        observation_paths,
    )
    code_blocks = _workflow_yaml_code_blocks_by_label(workflow_yaml)
    target_block = code_blocks.get(block_label) if block_label else None
    target_metadata = _metadata_item_for_block_label(effective_metadata, block_label) if block_label else None
    submitted_goal_paths = _metadata_item_goal_value_paths(target_metadata)
    submitted_schema_paths = _metadata_item_extraction_schema_paths(target_metadata) if target_metadata else set()
    target_code = str(target_block.get("code") or "") if target_block is not None else ""
    submitted_code_paths = _code_block_produced_output_paths(target_code)
    missing_metadata_paths = sorted(observation_paths - submitted_goal_paths)
    missing_schema_paths = sorted(required_paths - submitted_schema_paths)
    missing_return_paths = sorted(required_paths - submitted_code_paths)
    shape_violations: list[str] = []
    declaration_only_contract = bool(declaration_paths) and not observation_paths

    def _root_envelope_unproved(paths: set[str]) -> bool:
        if paths != {_VALUE_BEARING_ROOT_GUIDANCE_PATH}:
            return False
        return _root_output_envelope_state(target_code) != "proven"

    if enforce_value_bearing_liveness:
        if contract.liveness is _OutputContractLiveness.DEGRADED_EMPTY or declaration_only_contract:
            if (
                target_block is None
                or _root_envelope_unproved(required_paths)
                or _statically_lacks_value_bearing_observation_paths(target_code, required_paths)
            ):
                shape_violations.append(_OUTPUT_CONTRACT_VALUE_REQUIRED_REASON_CODE)
        elif target_block is not None:
            if _root_envelope_unproved(observation_paths) or _statically_lacks_value_bearing_observation_paths(
                target_code, observation_paths
            ):
                shape_violations.append(_OUTPUT_CONTRACT_VALUE_REQUIRED_REASON_CODE)
    if not block_label:
        shape_violations.append("ambiguous_output_owner" if owner_labels else "missing_output_owner")
    elif target_block is None:
        shape_violations.append("missing_output_block")

    signature = _output_contract_signature(ctx=ctx, required_paths=required_paths)
    effective_missing_return_paths = missing_return_paths
    runtime_signature = _runtime_output_contract_signature(runtime_contract)
    metadata_repair_contract = (
        _metadata_repair_contract(
            block_labels=[block_label],
            required_paths=observation_paths,
            source=source,
            reason_code=reason_code,
            declaration_paths=declaration_paths,
        )
        if block_label
        else None
    )
    repair = _metadata_output_repair_context(
        block_labels=[block_label] if block_label else [],
        required_paths=observation_paths,
        coverage_reason_code=reason_code,
        source=source,
        summary="Submitted workflow does not satisfy the requested output contract.",
        declaration_paths=declaration_paths,
    )
    missing_paths = sorted(
        set(missing_metadata_paths)
        | set(missing_schema_paths)
        | set(effective_missing_return_paths)
        | (required_paths if shape_violations else set())
    )
    value_bearing_output_required = _OUTPUT_CONTRACT_VALUE_REQUIRED_REASON_CODE in shape_violations
    payload: dict[str, Any] = {
        "reason_code": (
            _OUTPUT_CONTRACT_VALUE_REQUIRED_REASON_CODE
            if value_bearing_output_required
            else _OUTPUT_CONTRACT_REJECT_REASON_CODE
        ),
        "block_label": block_label,
        "canonical_required_child_paths": sorted(required_paths),
        "declaration_only_child_paths": sorted(declaration_paths),
        "contract_liveness": contract.liveness.value,
        "degraded_request_slots": [slot.to_payload() for slot in contract.degraded_request_slots],
        "source": source,
        "metadata_contract_source": source,
        "metadata_contract_reason_code": reason_code,
        "missing_goal_value_paths": missing_metadata_paths,
        "missing_extraction_schema_paths": missing_schema_paths,
        "missing_code_return_paths": effective_missing_return_paths,
        "shape_violations": shape_violations,
        "reject_reason": (
            _OUTPUT_CONTRACT_VALUE_REQUIRED_REASON_CODE
            if value_bearing_output_required
            else _OUTPUT_CONTRACT_REJECT_REASON_CODE
        ),
        "canonical_output_contract_signature": signature,
        "canonical_runtime_output_contract_signature": runtime_signature,
        "runtime_output_workflow_run_id": runtime_contract.workflow_run_id if runtime_contract is not None else "",
        "runtime_output_repair_facts": runtime_contract.facts if runtime_contract is not None else [],
        "output_owner_labels": owner_labels,
        "metadata_repair_contract": metadata_repair_contract,
        "missing_requested_output_facts": _missing_requested_output_facts(
            missing_paths,
            reason_code=reason_code,
            declaration_paths=declaration_paths,
        ),
    }
    progress_data = _code_repair_progress_data(
        repair,
        missing_requested_output_facts=payload["missing_requested_output_facts"],
        metadata_repair_contract=metadata_repair_contract,
    )
    progress_data.update(payload)
    return _OutputContractEvaluation(
        block_label=block_label,
        required_paths=required_paths,
        observation_paths=observation_paths,
        declaration_paths=declaration_paths,
        source=source,
        reason_code=reason_code,
        missing_metadata_paths=missing_metadata_paths,
        missing_schema_paths=missing_schema_paths,
        missing_return_paths=effective_missing_return_paths,
        shape_violations=shape_violations,
        canonical_signature=signature,
        payload=progress_data,
        repair_context=repair,
    )


_METADATA_CONVERGENCE_DIRECTIVE_BLOCKER = "missing_code_artifact_metadata"


def _output_path_root(path: str) -> str:
    return path.split(".", 1)[0].split("[", 1)[0].strip()


def _output_path_has_child(path: str) -> bool:
    return "." in path or "[" in path


def _meaningful_runtime_output_roots(value: object, *, prefix: str = "") -> set[str]:
    roots: set[str] = set()
    if isinstance(value, Mapping):
        for raw_key, child in value.items():
            if not isinstance(raw_key, str):
                continue
            key = raw_key.strip()
            if not key or key == "evidence_text" or not _is_structural_runtime_output_key(key):
                continue
            path = f"{prefix}.{key}" if prefix else key
            if _runtime_output_value_is_meaningful(child):
                roots.add(path.split(".", 1)[0])
                roots.update(_meaningful_runtime_output_roots(child, prefix=path))
        return roots
    if isinstance(value, list):
        for item in value:
            roots.update(_meaningful_runtime_output_roots(item, prefix=prefix))
    return roots


def _runtime_output_value_is_meaningful(value: object) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, Mapping):
        return any(_runtime_output_value_is_meaningful(item) for item in value.values())
    if isinstance(value, list):
        return any(_runtime_output_value_is_meaningful(item) for item in value)
    return True


class _ProducedOutputRoots(NamedTuple):
    roots: set[str]
    abstained: bool = False


def _code_block_produced_output_paths(code: str) -> set[str]:
    try:
        tree = ast.parse(textwrap.dedent(code).strip() or "pass")
    except SyntaxError:
        return set()
    scope_statements = list(_iter_top_level_scope(tree.body))
    dict_assignments: dict[str, set[str]] = {}
    helper_return_paths = _helper_function_literal_return_paths(tree.body)
    returned_paths: set[str] = set()
    for node in scope_statements:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            dict_paths = _dict_literal_string_key_paths(node.value, dict_assignments)
            if dict_paths:
                dict_assignments[node.targets[0].id] = dict_paths
        elif isinstance(node, ast.Assign):
            _apply_literal_dict_key_assignment(dict_assignments, node)
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) and node.value is not None:
                dict_assignments[node.target.id] = _dict_literal_string_key_paths(node.value, dict_assignments)
            _apply_literal_dict_key_assignment(dict_assignments, node)
        elif isinstance(node, ast.AugAssign):
            _apply_literal_dict_key_assignment(dict_assignments, node)
        elif isinstance(node, ast.Return) and node.value is not None:
            returned_paths.update(_return_output_paths(node.value, dict_assignments, helper_return_paths))
    return returned_paths


def _output_path_direct_child(path: str, root: str) -> str:
    if not path.startswith(root + "."):
        return ""
    child = path[len(root) + 1 :]
    return re.split(r"[.\[]", child, maxsplit=1)[0].strip()


def _return_scaffold_name_is_safe(name: str) -> bool:
    return name.isidentifier() and not keyword.iskeyword(name)


def _dict_subscript_target_name(target: ast.expr) -> str | None:
    if isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name):
        return target.value.id
    return None


def _literal_dict_key_assignment(target: ast.expr) -> tuple[str, str] | None:
    if not isinstance(target, ast.Subscript) or not isinstance(target.value, ast.Name):
        return None
    key_node = target.slice
    if isinstance(key_node, ast.Constant) and isinstance(key_node.value, str) and key_node.value.strip():
        return target.value.id, key_node.value.strip()
    return None


def _apply_literal_dict_key_assignment(
    dict_assignments: dict[str, set[str]],
    dynamic_dict_assignment_names_or_node: set[str] | ast.Assign | ast.AnnAssign | ast.AugAssign,
    node: ast.Assign | ast.AnnAssign | ast.AugAssign | None = None,
) -> None:
    dynamic_dict_assignment_names: set[str] | None
    if node is None:
        dynamic_dict_assignment_names = None
        node = cast(ast.Assign | ast.AnnAssign | ast.AugAssign, dynamic_dict_assignment_names_or_node)
    else:
        dynamic_dict_assignment_names = cast(set[str], dynamic_dict_assignment_names_or_node)
    targets = list(node.targets) if isinstance(node, ast.Assign) else [node.target]
    for target in targets:
        assignment = _literal_dict_key_assignment(target)
        target_name = _dict_subscript_target_name(target)
        if assignment is None:
            if dynamic_dict_assignment_names is not None and target_name in dict_assignments:
                dynamic_dict_assignment_names.add(target_name)
            continue
        name, key = assignment
        if name in dict_assignments:
            dict_assignments[name].add(key)


def _return_output_roots(
    node: ast.expr,
    dict_assignments: Mapping[str, set[str]],
    dynamic_dict_assignment_names: set[str],
    helper_return_roots: Mapping[str, _ProducedOutputRoots],
) -> _ProducedOutputRoots:
    if isinstance(node, ast.Await):
        return _return_output_roots(node.value, dict_assignments, dynamic_dict_assignment_names, helper_return_roots)
    if isinstance(node, ast.Name):
        if node.id in dict_assignments:
            return _ProducedOutputRoots(
                set(dict_assignments.get(node.id, set())), node.id in dynamic_dict_assignment_names
            )
        return _ProducedOutputRoots(set(), True)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        return helper_return_roots.get(node.func.id, _ProducedOutputRoots(set(), True))
    if isinstance(node, ast.Dict):
        return _dict_literal_output_roots(node)
    if isinstance(node, ast.List):
        return _list_literal_output_roots(node)
    if isinstance(node, (ast.Constant, ast.Tuple, ast.Set)):
        return _ProducedOutputRoots(set(), False)
    return _ProducedOutputRoots(set(), True)


def _return_output_paths(
    node: ast.expr,
    dict_assignments: Mapping[str, set[str]],
    helper_return_paths: Mapping[str, set[str]],
) -> set[str]:
    if isinstance(node, ast.Await):
        return _return_output_paths(node.value, dict_assignments, helper_return_paths)
    if isinstance(node, ast.Name):
        return set(dict_assignments.get(node.id, set()))
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        return set(helper_return_paths.get(node.func.id, set()))
    return _dict_literal_string_key_paths(node, dict_assignments)


def _list_literal_output_roots(node: ast.List) -> _ProducedOutputRoots:
    if not node.elts:
        return _ProducedOutputRoots(set(), False)
    if all(isinstance(element, ast.Dict) for element in node.elts):
        roots: set[str] = set()
        abstained = False
        for element in node.elts:
            produced = _dict_literal_output_roots(cast(ast.Dict, element))
            roots.update(produced.roots)
            abstained = abstained or produced.abstained
        return _ProducedOutputRoots(roots, abstained)
    if all(isinstance(element, ast.Constant) for element in node.elts):
        return _ProducedOutputRoots(set(), False)
    return _ProducedOutputRoots(set(), True)


def _helper_function_literal_return_paths(statements: list[ast.stmt]) -> dict[str, set[str]]:
    helpers: dict[str, set[str]] = {}
    for statement in statements:
        if not isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        dict_assignments: dict[str, set[str]] = {}
        paths: set[str] = set()
        for helper_statement in _iter_top_level_scope(statement.body):
            if (
                isinstance(helper_statement, ast.Assign)
                and len(helper_statement.targets) == 1
                and isinstance(helper_statement.targets[0], ast.Name)
            ):
                dict_paths = _dict_literal_string_key_paths(helper_statement.value, dict_assignments)
                if isinstance(helper_statement.value, ast.Dict):
                    dict_assignments[helper_statement.targets[0].id] = dict_paths
            elif isinstance(helper_statement, ast.Assign):
                _apply_literal_dict_key_assignment(dict_assignments, helper_statement)
            elif isinstance(helper_statement, ast.AnnAssign):
                if isinstance(helper_statement.target, ast.Name) and isinstance(helper_statement.value, ast.Dict):
                    dict_assignments[helper_statement.target.id] = _dict_literal_string_key_paths(
                        helper_statement.value, dict_assignments
                    )
                _apply_literal_dict_key_assignment(dict_assignments, helper_statement)
            elif isinstance(helper_statement, ast.AugAssign):
                _apply_literal_dict_key_assignment(dict_assignments, helper_statement)
            elif isinstance(helper_statement, ast.Return) and helper_statement.value is not None:
                paths.update(_return_output_paths(helper_statement.value, dict_assignments, {}))
        if paths:
            helpers[statement.name] = paths
    return helpers


def _dict_literal_output_roots(node: ast.Dict) -> _ProducedOutputRoots:
    roots: set[str] = set()
    abstained = False
    for key in node.keys:
        if isinstance(key, ast.Constant) and isinstance(key.value, str) and key.value.strip():
            roots.add(key.value.strip())
        else:
            abstained = True
    return _ProducedOutputRoots(roots, abstained)


def _dict_literal_string_key_paths(
    node: ast.expr,
    dict_assignments: Mapping[str, set[str]],
    *,
    prefix: str = "",
) -> set[str]:
    if isinstance(node, ast.List):
        array_prefix = f"{prefix}[]" if prefix else "[]"
        array_paths: set[str] = set()
        for item in node.elts:
            array_paths.update(_dict_literal_string_key_paths(item, dict_assignments, prefix=array_prefix))
        return array_paths
    if not isinstance(node, ast.Dict):
        return set()
    paths: set[str] = set()
    for key_node, value_node in zip(node.keys, node.values):
        if not (isinstance(key_node, ast.Constant) and isinstance(key_node.value, str) and key_node.value.strip()):
            continue
        path = f"{prefix}.{key_node.value.strip()}" if prefix else key_node.value.strip()
        paths.add(path)
        if isinstance(value_node, ast.Dict):
            paths.update(_dict_literal_string_key_paths(value_node, dict_assignments, prefix=path))
        elif isinstance(value_node, ast.List):
            array_prefix = f"{path}[]"
            for item in value_node.elts:
                paths.update(_dict_literal_string_key_paths(item, dict_assignments, prefix=array_prefix))
        elif isinstance(value_node, ast.Name):
            for child_path in dict_assignments.get(value_node.id, set()):
                paths.add(f"{path}{child_path}" if child_path.startswith("[]") else f"{path}.{child_path}")
    return paths


def _locator_alias_selectors(tree: ast.AST) -> dict[str, set[str]]:
    aliases: dict[str, set[str]] = {}

    def record(target: ast.AST, value: ast.AST | None) -> None:
        if not isinstance(target, ast.Name) or value is None:
            return
        selectors = _locator_receiver_selectors(value, aliases)
        if selectors:
            aliases[target.id] = selectors

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                record(target, node.value)
            continue
        if isinstance(node, ast.AnnAssign):
            record(node.target, node.value)
    return aliases


def _locator_receiver_selectors(node: ast.AST, aliases: Mapping[str, set[str]]) -> set[str]:
    while isinstance(node, ast.Attribute) and node.attr in {"first", "last"}:
        node = node.value
    if isinstance(node, ast.Name):
        return set(aliases.get(node.id, set()))
    if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
        return set()
    if node.func.attr in {"first", "last", "nth", "filter"}:
        return _locator_receiver_selectors(node.func.value, aliases)
    if node.func.attr != "locator" or not node.args:
        return set()
    receiver = node.func.value
    if not isinstance(receiver, ast.Name) or receiver.id != "page":
        return set()
    selector = node.args[0]
    if isinstance(selector, ast.Constant) and isinstance(selector.value, str):
        value = selector.value.strip()
        return {value} if value else set()
    return set()


def _call_chain_contains_method(node: ast.AST, method_name: str) -> bool:
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        if node.func.attr == method_name:
            return True
        return _call_chain_contains_method(node.func.value, method_name)
    if isinstance(node, ast.Attribute):
        return _call_chain_contains_method(node.value, method_name)
    return False


def _return_value_is_meaningful(
    node: ast.expr | None,
    helper_return_roots: Mapping[str, _ProducedOutputRoots],
) -> bool:
    if node is None:
        return False
    if isinstance(node, ast.Await):
        return _return_value_is_meaningful(node.value, helper_return_roots)
    if isinstance(node, ast.Constant) and node.value is None:
        return False
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        produced = helper_return_roots.get(node.func.id)
        if produced is not None:
            return bool(produced.roots) or produced.abstained
        return True
    if (
        isinstance(node, (ast.Dict, ast.List, ast.Tuple, ast.Set))
        and not getattr(node, "elts", None)
        and not getattr(node, "keys", None)
    ):
        return False
    return True


def _code_block_parameter_keys(block: Mapping[str, Any]) -> frozenset[str]:
    raw_keys = block.get("parameter_keys")
    keys = {key for key in raw_keys if isinstance(key, str) and key} if isinstance(raw_keys, list) else set()
    # Synthesized blocks may submit full parameter rows before the persist seam
    # re-derives them into `parameter_keys`, so validate both sources.
    raw_parameters = block.get("parameters")
    if isinstance(raw_parameters, list):
        keys.update(
            str(parameter.get("key") or "").strip()
            for parameter in raw_parameters
            if isinstance(parameter, Mapping) and str(parameter.get("key") or "").strip()
        )
    return frozenset(keys)


def _conflict_marker_for_line(line: str) -> str | None:
    # Match marker text after incidental whitespace, while callers decide
    # whether indented markers are valid YAML string content for their surface.
    stripped = line.strip()
    if not stripped:
        return None
    if stripped == "=======":
        return stripped
    for prefix in ("<<<<<<<", ">>>>>>>"):
        if stripped == prefix or stripped.startswith(f"{prefix} "):
            return stripped
    return None


def _raw_workflow_yaml_conflict_marker_error(workflow_yaml: str) -> str | None:
    for line_number, line in enumerate(workflow_yaml.splitlines(), start=1):
        marker = _conflict_marker_for_line(line)
        if marker is not None and line == line.lstrip():
            return (
                f"Workflow YAML contains unresolved conflict marker `{marker}` on line {line_number}. "
                "Remove every git conflict marker line and submit valid workflow YAML before retrying."
            )
    return None


_ORDERED_CHILD_BLOCK_LIST_KEYS = ("loop_blocks", "blocks")
_ORDERED_BRANCH_LIST_KEYS = ("branch_conditions", "branches", "ordered_branches")


def _code_repair_progress_data(
    repair_context: CodeAuthoringRepairContext | None = None,
    *,
    missing_requested_output_facts: list[dict[str, object]] | None = None,
    metadata_repair_contract: dict[str, object] | None = None,
) -> dict[str, Any]:
    """Tag a code-authoring reject so the streaming adapter renders it as quiet de-duplicated progress."""
    data: dict[str, Any] = {
        "surface_kind": CODE_REPAIR_PROGRESS_SURFACE_KIND,
        "progress_text": CODE_REPAIR_PROGRESS_TEXT,
    }
    if repair_context is not None:
        data["authoring_repair_context"] = repair_context.model_dump(mode="json")
    if missing_requested_output_facts:
        data["missing_requested_output_facts"] = missing_requested_output_facts
    if metadata_repair_contract:
        data["metadata_repair_contract"] = metadata_repair_contract
    return data


def _code_seam_rejection_user_summary(*, metadata_rejected: bool, code_rejected: bool) -> str:
    if metadata_rejected and code_rejected:
        return "I need to adjust the workflow's code and its verification details before testing."
    if code_rejected:
        return "I need to adjust the workflow's code so it can run safely before testing."
    return "I need to adjust how the workflow verifies its results before testing."


def _compiled_authoring_user_summary() -> str:
    return "I need to bind the compiled browser-step code safely before saving this workflow."


def _raw_metadata_item_mapping(raw_item: Any) -> Mapping[str, Any] | None:
    if isinstance(raw_item, CodeArtifactMetadata):
        return raw_item.model_dump(mode="json", exclude_none=True)
    if isinstance(raw_item, Mapping):
        return raw_item
    return None


def _raw_metadata_covers_output_label(raw_metadata: Any, label: str, *, candidate_labels: list[str]) -> bool:
    if not label:
        return False
    unlabeled_declares_goal_values = False
    for raw_item in _code_artifact_metadata_items(raw_metadata):
        item = _raw_metadata_item_mapping(raw_item)
        if item is None:
            continue
        item_label = str(item.get("block_label") or "").strip()
        if item_label == label and _artifact_declares_goal_values(item):
            return True
        if not item_label and _artifact_declares_goal_values(item):
            unlabeled_declares_goal_values = True
    return len(candidate_labels) == 1 and unlabeled_declares_goal_values


def _raw_metadata_declares_goal_values_for_block(raw_metadata: Any, label: str) -> bool:
    if not label:
        return False
    for raw_item in _code_artifact_metadata_items(raw_metadata):
        item = _raw_metadata_item_mapping(raw_item)
        if item is None:
            continue
        item_label = str(item.get("block_label") or "").strip()
        if item_label and item_label != label:
            continue
        if _artifact_declares_goal_values(item):
            return True
    return False


_FLAT_STRING_TEXT_METHODS = frozenset({"inner_text", "text_content", "inner_html", "content"})


def _expr_is_flat_string(node: ast.expr, string_locals: set[str]) -> bool:
    """True only for expressions that are unambiguously a single text blob: a string
    literal/f-string, a `.inner_text()/.text_content()/.inner_html()` read, a
    `str(...)` cast, a `str.join(...)`, string concatenation, or a local bound to one
    of those. Anything ambiguous returns False so the validator never false-positives."""
    if isinstance(node, ast.Await):
        return _expr_is_flat_string(node.value, string_locals)
    if isinstance(node, ast.Constant):
        return isinstance(node.value, str)
    if isinstance(node, ast.JoinedStr):
        return True
    if isinstance(node, ast.Name):
        return node.id in string_locals
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _expr_is_flat_string(node.left, string_locals) or _expr_is_flat_string(node.right, string_locals)
    if isinstance(node, ast.Call):
        func = node.func
        if isinstance(func, ast.Attribute):
            if func.attr in _FLAT_STRING_TEXT_METHODS:
                return True
            if func.attr == "join":
                return True
            if func.attr in {"strip", "lstrip", "rstrip", "lower", "upper"}:
                return _expr_is_flat_string(func.value, string_locals)
        if isinstance(func, ast.Name) and func.id == "str":
            return True
    return False


def _expr_is_structured(node: ast.expr) -> bool:
    if isinstance(node, ast.Await):
        return _expr_is_structured(node.value)
    return isinstance(node, (ast.Dict, ast.List, ast.DictComp, ast.ListComp, ast.SetComp, ast.Set, ast.Tuple))


_NESTED_SCOPE_NODES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda, ast.ClassDef)


def _iter_top_level_scope(statements: list[ast.stmt]) -> Iterator[ast.stmt]:
    """Yield statements in the snippet's own scope, descending into control flow
    (if/for/while/with/try) but never into nested function/class bodies."""
    for statement in statements:
        yield statement
        if isinstance(statement, _NESTED_SCOPE_NODES):
            continue
        for child in ast.iter_child_nodes(statement):
            if isinstance(child, ast.stmt):
                yield from _iter_top_level_scope([child])
            elif isinstance(child, (ast.ExceptHandler, ast.match_case)):
                yield from _iter_top_level_scope(child.body)


def _code_block_returns_flat_string(code: str) -> bool:
    """True when every top-level `return` in the snippet yields a flat text blob and
    none yields a structured value. Returns inside nested functions, and indeterminate
    or structured returns, are not flagged."""
    try:
        tree = ast.parse(textwrap.dedent(code).strip() or "pass")
    except SyntaxError:
        return False

    scope_statements = list(_iter_top_level_scope(tree.body))
    string_locals: set[str] = set()
    for node in scope_statements:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            name = node.targets[0].id
            if _expr_is_flat_string(node.value, string_locals):
                string_locals.add(name)
            else:
                string_locals.discard(name)

    returns = [node for node in scope_statements if isinstance(node, ast.Return) and node.value is not None]
    if not returns:
        return False
    if any(_expr_is_structured(node.value) for node in returns if node.value is not None):
        return False
    return all(_expr_is_flat_string(node.value, string_locals) for node in returns if node.value is not None)


def _function_body_has_structured_return(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    own_scope = list(_iter_top_level_scope(node.body))
    structured_locals: set[str] = set()
    for inner in own_scope:
        if isinstance(inner, ast.Assign) and len(inner.targets) == 1 and isinstance(inner.targets[0], ast.Name):
            name = inner.targets[0].id
            if _expr_is_structured(inner.value):
                structured_locals.add(name)
            else:
                structured_locals.discard(name)
    for inner in own_scope:
        if not isinstance(inner, ast.Return) or inner.value is None:
            continue
        if _expr_is_structured(inner.value):
            return True
        if isinstance(inner.value, ast.Name) and inner.value.id in structured_locals:
            return True
    return False


def _name_loaded_in(statements: list[ast.stmt], name: str, *, skip: ast.AST) -> bool:
    skip_nodes = set(ast.walk(skip))
    for statement in statements:
        for inner in ast.walk(statement):
            if inner in skip_nodes:
                continue
            if isinstance(inner, ast.Name) and isinstance(inner.ctx, ast.Load) and inner.id == name:
                return True
    return False


def _code_block_returns_uninvoked_structured_function(code: str) -> bool:
    """True when the snippet's only structured data lives in a nested function that the
    top-level scope never invokes, returns, or binds — the shared wrapper then captures
    the function object instead of its data. Top-level structured returns or structured
    local bindings (legit implicit capture) are not flagged, and anything indeterminate
    returns False."""
    # CodeBlock wraps the snippet and appends `return __capture_locals()`, so a nested
    # function defined-but-never-called is captured as a function object, not its data.
    try:
        tree = ast.parse(textwrap.dedent(code).strip() or "pass")
    except SyntaxError:
        return False

    scope_statements = list(_iter_top_level_scope(tree.body))
    for statement in scope_statements:
        if isinstance(statement, ast.Return) and statement.value is not None and _expr_is_structured(statement.value):
            return False
        if isinstance(statement, ast.Assign) and _expr_is_structured(statement.value):
            return False

    structured_functions = [
        statement
        for statement in scope_statements
        if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef))
        and _function_body_has_structured_return(statement)
    ]
    if not structured_functions:
        return False
    return all(not _name_loaded_in(scope_statements, function.name, skip=function) for function in structured_functions)


def _artifact_declares_goal_values(artifact: Mapping[str, Any]) -> bool:
    for field_name in ("claimed_outcomes", "terminal_verifier_expectations"):
        for row in _artifact_rows(artifact.get(field_name)):
            if _artifact_goal_value_paths(row.get("goal_value_paths")):
                return True
    return False


def _artifact_goal_value_roots(artifact: Mapping[str, Any]) -> set[str]:
    roots: set[str] = set()
    for field_name in ("claimed_outcomes", "terminal_verifier_expectations"):
        for row in _artifact_rows(artifact.get(field_name)):
            for path in _artifact_goal_value_paths(row.get("goal_value_paths")):
                root = path.split(".", 1)[0].split("[", 1)[0].strip()
                if root:
                    roots.add(root)
    return roots


def _target_names(target: ast.expr) -> set[str]:
    if isinstance(target, ast.Name):
        return {target.id}
    if isinstance(target, ast.Starred):
        return _target_names(target.value)
    if isinstance(target, (ast.Tuple, ast.List)):
        names: set[str] = set()
        for element in target.elts:
            names.update(_target_names(element))
        return names
    return set()


def _pattern_bound_names(pattern: ast.pattern) -> set[str]:
    if isinstance(pattern, ast.MatchAs):
        bound_names = {pattern.name} if pattern.name else set()
        if pattern.pattern is not None:
            bound_names.update(_pattern_bound_names(pattern.pattern))
        return bound_names
    if isinstance(pattern, ast.MatchStar):
        return {pattern.name} if pattern.name else set()
    names: set[str] = set()
    for child in ast.iter_child_nodes(pattern):
        if isinstance(child, ast.pattern):
            names.update(_pattern_bound_names(child))
    return names


def _assigned_top_level_names(statements: list[ast.stmt]) -> set[str]:
    names: set[str] = set()
    for node in _iter_top_level_scope(statements):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                names.update(_target_names(target))
        elif isinstance(node, ast.AnnAssign):
            names.update(_target_names(node.target))
        elif isinstance(node, (ast.AugAssign, ast.NamedExpr)):
            names.update(_target_names(node.target))
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            names.update(_target_names(node.target))
    return names


def _submitted_scope_nodes(tree: ast.AST) -> list[ast.AST]:
    if (
        isinstance(tree, ast.Module)
        and len(tree.body) == 1
        and isinstance(tree.body[0], (ast.AsyncFunctionDef, ast.FunctionDef))
    ):
        roots: list[ast.AST] = list(tree.body[0].body)
    else:
        roots = [tree]
    nodes: list[ast.AST] = []
    stack = list(reversed(roots))
    while stack:
        node = stack.pop()
        nodes.append(node)
        if isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        stack.extend(reversed(list(ast.iter_child_nodes(node))))
    return nodes


def _assigned_submitted_parameter_keys(code: str, parameter_keys: list[str]) -> list[str]:
    protected = {key for key in parameter_keys if key}
    if not protected:
        return []
    tree = _wrapped_code_ast(code)
    if tree is None:
        return []
    assigned: set[str] = set()
    for node in _submitted_scope_nodes(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                assigned.update(_target_names(target))
        elif isinstance(node, ast.AnnAssign):
            assigned.update(_target_names(node.target))
        elif isinstance(node, (ast.AugAssign, ast.NamedExpr)):
            assigned.update(_target_names(node.target))
        elif isinstance(node, (ast.For, ast.AsyncFor)):
            assigned.update(_target_names(node.target))
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if item.optional_vars is not None:
                    assigned.update(_target_names(item.optional_vars))
        elif isinstance(node, ast.ExceptHandler) and node.name:
            assigned.add(node.name)
        elif isinstance(node, ast.Match):
            for case in node.cases:
                assigned.update(_pattern_bound_names(case.pattern))
    return sorted(assigned & protected)


def _missing_declared_output_roots(code: str, goal_roots: set[str]) -> set[str] | None:
    if not goal_roots:
        return None
    try:
        tree = ast.parse(textwrap.dedent(code).strip() or "pass")
    except SyntaxError:
        # Code safety reports syntax errors first; avoid layering output-root errors onto invalid code.
        return None
    scope_statements = list(_iter_top_level_scope(tree.body))
    if any(isinstance(node, ast.Return) and node.value is not None for node in scope_statements):
        return None
    assigned_names = _assigned_top_level_names(tree.body)
    missing = goal_roots - assigned_names
    return missing or None


def _extraction_return_shape_error(
    label: str,
    artifact: Mapping[str, Any],
    code: str,
    *,
    require_declared_output: bool = False,
) -> str | None:
    """Reject an extraction-intent code block whose declared goal values do not reach
    the block output as a keyed structure: a flat text blob, or structured data trapped
    in an uninvoked nested function. Extraction-intent is the existing `goal_value_paths`
    signal; non-extraction blocks are never subject to this."""
    if not _artifact_declares_goal_values(artifact) or not code.strip():
        return None
    if _is_download_intent(artifact, code):
        return None
    if _code_block_returns_flat_string(code):
        return (
            f"Code block `{label}` declares `goal_value_paths` but `return`s a flat text blob "
            "(e.g. `page.inner_text(...)`/`text_content(...)`). Return a keyed structure instead: a dict, or an "
            "array of objects for repeated records, whose declared goal values resolve to named scalar fields "
            '(for example `return {"records": [{"number": "...", "expiration_date": "..."}]}`). A single value '
            'is fine as a keyed scalar (`{"<field>": value}`); do not array-wrap it.'
        )
    if _code_block_returns_uninvoked_structured_function(code):
        return (
            f"Code block `{label}` declares `goal_value_paths` but its structured `return` sits inside a nested "
            "function the top level never calls, so the block captures the function object instead of the data. "
            "Call that function and return its result (e.g. `return await run(page)`), or build the keyed "
            "structure at the top level so the declared goal values reach the block output."
        )
    if require_declared_output:
        missing_roots = _missing_declared_output_roots(code, _artifact_goal_value_roots(artifact))
        if missing_roots:
            missing = ", ".join(f"`{root}`" for root in sorted(missing_roots))
            return (
                f"Code block `{label}` declares `goal_value_paths` but does not return a keyed structure or leave "
                f"top-level output local(s) matching the declared path root(s): {missing}. Add an explicit "
                "structured `return` (a dict, or an array of objects for repeated records), or assign those "
                "top-level locals so the implicit code-block output contains the declared goal values."
            )
    return None


def _parse_extraction_schema(value: Any) -> dict[str, Any] | None:
    """Coerce a declared `extraction_schema` to a JSON-Schema object dict, or None when
    absent / disabled (`null`, empty) / still an unfilled `<fill...>` placeholder / not a
    parseable object. Accepts a JSON string (the tool-facing form) or an already-decoded
    dict (FE / direct callers)."""
    if isinstance(value, dict):
        return value or None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or text.casefold() in {"null", "none"} or text.casefold().startswith("<fill"):
        return None
    try:
        parsed = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) and parsed else None


def _artifact_extraction_schema_values(artifact: Mapping[str, Any]) -> list[Any]:
    return [value for value, _provenance in _artifact_extraction_schema_entries(artifact)]


def _artifact_extraction_schema_entries(artifact: Mapping[str, Any]) -> list[tuple[Any, ExtractionSchemaProvenance]]:
    values: list[tuple[Any, ExtractionSchemaProvenance]] = []
    for field_name in ("claimed_outcomes", "terminal_verifier_expectations"):
        for row in _artifact_rows(artifact.get(field_name)):
            schema = row.get("extraction_schema")
            if schema is not None and not (isinstance(schema, str) and not schema.strip()):
                provenance: ExtractionSchemaProvenance = (
                    "self_authored" if row.get("extraction_schema_provenance") == "self_authored" else "user_edited"
                )
                values.append((schema, provenance))
    return values


def _schema_object_property_names(schema: Mapping[str, Any]) -> tuple[set[str], set[str]] | None:
    """Property names and required names for the record-level object of a data schema.

    Returns the (properties, required) name sets for an `object` schema, or for the
    `items` object of an `array` schema (records-style). Returns None when the schema
    declares no statically-readable record object, so reconciliation degrades to tolerant."""
    schema_type = schema.get("type")
    if schema_type == "array":
        items = schema.get("items")
        if isinstance(items, Mapping):
            return _schema_object_property_names(items)
        return None
    properties = schema.get("properties")
    if not isinstance(properties, Mapping):
        return None
    property_names = {str(name) for name in properties}
    required = schema.get("required")
    required_names = {str(name) for name in required} if isinstance(required, list) else set()
    return property_names, required_names & property_names


def _top_level_return_dict_keys(code: str) -> set[str] | None:
    """Top-level string keys of the snippet's returned dict literal (or the record
    objects inside a returned list literal). Returns None when no top-level dict/list
    literal return is statically determinable, so a dynamically-built return is never
    false-rejected and falls through to the runtime validate/fill pass."""
    try:
        tree = ast.parse(textwrap.dedent(code).strip() or "pass")
    except SyntaxError:
        return None

    return_values: list[ast.expr] = []
    for node in _iter_top_level_scope(tree.body):
        if isinstance(node, ast.Return) and node.value is not None:
            return_values.append(node.value)
    if not return_values:
        return None

    keys: set[str] = set()
    for value in return_values:
        unwrapped = value.value if isinstance(value, ast.Await) else value
        if isinstance(unwrapped, ast.Dict):
            keys |= _dict_keys(unwrapped)
        elif isinstance(unwrapped, ast.List):
            for element in unwrapped.elts:
                if isinstance(element, ast.Dict):
                    keys |= _dict_keys(element)
                else:
                    return None
        else:
            return None
    return keys


def _extraction_schema_conformance_error(label: str, artifact: Mapping[str, Any], code: str) -> str | None:
    """Enforce the confirmed `extraction_schema` against the authored return shape. Runs
    in addition to (never instead of) `_extraction_return_shape_error`. A declared-but-malformed
    schema is rejected; a top-level return dict literal whose keys omit a required schema field is
    rejected; a dynamically-built return cannot be statically reconciled and defers to the
    runtime validate/fill pass."""
    declared = _artifact_extraction_schema_values(artifact)
    schemas: list[dict[str, Any]] = []
    for value in declared:
        # An unfilled `<fill...>` slot is a not-yet-confirmed schema, not a malformed one;
        # leave it for the model to fill, the same way unfilled goal_value_paths are tolerated.
        if isinstance(value, str) and _is_unfilled_artifact_placeholder(value.strip()):
            continue
        parsed = _parse_extraction_schema(value)
        if parsed is None or not validate_schema(parsed):
            return (
                f"Code block `{label}` declares an `extraction_schema` that is not valid JSON Schema. "
                "Provide a JSON Schema (a JSON object with named fields and types, serialized as a string), or "
                "remove `extraction_schema` to fall back to `goal_value_paths` alone."
            )
        schemas.append(parsed)
    if not schemas:
        return None
    if _is_download_intent(artifact, code) or not code.strip():
        return None
    return_keys = _top_level_return_dict_keys(code)
    if return_keys is None:
        return None
    for schema in schemas:
        names = _schema_object_property_names(schema)
        if names is None:
            continue
        _property_names, required_names = names
        missing_required = sorted(required_names - return_keys)
        if missing_required:
            return (
                f"Code block `{label}` `return`s a keyed structure missing required field(s) "
                f"{', '.join(missing_required)} from the confirmed `extraction_schema`. Build the top-level "
                "return so every required schema field is a named key (a dict for one record, or an array of "
                "objects with those keys for repeated records)."
            )
    return None


def _top_level_path_segment(path: str) -> str:
    head = path.strip()
    for separator in (".", "[", "/"):
        index = head.find(separator)
        if index > 0:
            head = head[:index]
    return head.strip()


_STRUCTURAL_RUNTIME_OUTPUT_KEY_RE = re.compile(r"^[a-z]+(?:_[a-z]+)*(?:_[0-9])?$")
_SENSITIVE_RUNTIME_OUTPUT_KEY_TERMS = frozenset(
    {"api_key", "access_key", "password", "secret", "token", "credential", "email"}
)


def _is_structural_runtime_output_key(key: str) -> bool:
    return (
        _STRUCTURAL_RUNTIME_OUTPUT_KEY_RE.fullmatch(key) is not None
        and not keyword.iskeyword(key)
        and key not in _SENSITIVE_RUNTIME_OUTPUT_KEY_TERMS
        and not any(part in _SENSITIVE_RUNTIME_OUTPUT_KEY_TERMS for part in key.split("_"))
    )


def _verified_runtime_output_contract_paths(value: object, *, prefix: str = "") -> set[str]:
    paths: set[str] = set()
    if isinstance(value, Mapping):
        for raw_key, child in value.items():
            if not isinstance(raw_key, str):
                continue
            key = raw_key.strip()
            if not _is_structural_runtime_output_key(key):
                continue
            path = f"{prefix}.{key}" if prefix else key
            paths.add(path)
            paths |= _verified_runtime_output_contract_paths(child, prefix=path)
        return paths
    if isinstance(value, list):
        for item in value:
            paths |= _verified_runtime_output_contract_paths(item, prefix=prefix)
    return paths


def _verified_runtime_output_contract_paths_by_label(ctx: AgentContext, workflow_yaml: str) -> dict[str, set[str]]:
    if not _ember_authoring_capability(ctx).code_blocks:
        return {}
    code_block_labels = set(_workflow_yaml_code_blocks_by_label(workflow_yaml))
    return {
        label: paths
        for label, output in ctx.verified_block_outputs.items()
        if label in code_block_labels and (paths := _verified_runtime_output_contract_paths(output))
    }


def _known_output_contract_paths(artifact: Mapping[str, Any], code: str) -> set[str]:
    """Top-level field names the block is known to produce: the snippet's return-dict
    keys plus the confirmed `goal_value_paths`' top-level segments. Empty when neither
    is statically determinable, so the incompatibility check stays tolerant."""
    paths: set[str] = set()
    return_keys = _top_level_return_dict_keys(code)
    if return_keys:
        paths |= return_keys
    for field_name in ("claimed_outcomes", "terminal_verifier_expectations"):
        for row in _artifact_rows(artifact.get(field_name)):
            for path in _artifact_goal_value_paths(row.get("goal_value_paths")):
                segment = _top_level_path_segment(path)
                if segment:
                    paths.add(segment)
    return paths


def _schema_property_summary(schema: Mapping[str, Any]) -> str:
    names = _schema_object_property_names(schema)
    if names is None:
        return ""
    property_names, _required = names
    return ", ".join(sorted(property_names))


def _extraction_schema_incompatibility(
    label: str,
    artifact: Mapping[str, Any],
    code: str,
    *,
    verified_runtime_output_paths: set[str] | None = None,
) -> SchemaIncompatibility | None:
    """Detect an edited `extraction_schema` whose object property names overlap NONE of
    the block's known output contract. Unlike `_extraction_schema_conformance_error`,
    this fires even when `required` is empty: an optional-only field that maps to nothing
    the block produces is a non-repairable mismatch, not a tolerated gap. Stays tolerant
    when the contract or property names are not statically determinable."""
    if _is_download_intent(artifact, code) or not code.strip():
        return None
    known_paths = _known_output_contract_paths(artifact, code)
    if verified_runtime_output_paths:
        known_paths |= {_top_level_path_segment(path) for path in verified_runtime_output_paths}
    if not known_paths:
        return None
    incompatible: set[str] = set()
    summaries: list[str] = []
    for value, provenance in _artifact_extraction_schema_entries(artifact):
        if provenance != "user_edited":
            continue
        if isinstance(value, str) and _is_unfilled_artifact_placeholder(value.strip()):
            continue
        parsed = _parse_extraction_schema(value)
        if parsed is None or not validate_schema(parsed):
            continue
        names = _schema_object_property_names(parsed)
        if names is None:
            continue
        property_names, _required = names
        if not property_names or property_names & known_paths:
            continue
        incompatible |= property_names
        summary = _schema_property_summary(parsed)
        if summary and summary not in summaries:
            summaries.append(summary)
    if not incompatible:
        return None
    return SchemaIncompatibility(
        block_label=label,
        incompatible_paths=tuple(sorted(incompatible)),
        known_output_paths=tuple(sorted(known_paths)),
        edited_schema_summary="; ".join(summaries),
    )


_DOWNLOAD_DESCRIPTOR_LEAK_KEY_SET = frozenset({"downloaded_file_path", "download_url"})


def _download_descriptor_leak_finding(label: str, code: str) -> str | None:
    """A run cannot reveal this: it succeeds, and a local filesystem path or raw download URL
    lands in workflow output. The execution layer owns those keys."""
    try:
        tree = ast.parse(textwrap.dedent(code).strip() or "pass")
    except SyntaxError:
        return None
    leak_key_locals: set[str] = set()
    leaked = False
    for node in _iter_top_level_scope(tree.body):
        if isinstance(node, ast.Return) and node.value is not None:
            if _dict_keys(node.value) & _DOWNLOAD_DESCRIPTOR_LEAK_KEY_SET or (
                isinstance(node.value, ast.Name) and node.value.id in leak_key_locals
            ):
                leaked = True
                break
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            if _dict_keys(node.value) & _DOWNLOAD_DESCRIPTOR_LEAK_KEY_SET:
                leak_key_locals.add(node.targets[0].id)
    if not leaked:
        return None
    return (
        f"Code block `{label}` returns the raw descriptor keys "
        f"({', '.join(sorted(_DOWNLOAD_DESCRIPTOR_LEAK_KEY_SET))}), which put a local filesystem path or download "
        "URL into workflow output. The execution layer owns those; return a small descriptor such as "
        '`{"saved_as": dl_info.value.suggested_filename}` instead.'
    )


def _dict_keys(node: ast.expr) -> set[str]:
    if isinstance(node, ast.Await):
        return _dict_keys(node.value)
    if isinstance(node, ast.Dict):
        return {key.value for key in node.keys if isinstance(key, ast.Constant) and isinstance(key.value, str)}
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "dict" and not node.args:
        return {keyword.arg for keyword in node.keywords if keyword.arg is not None}
    return set()


_REGISTERED_DOWNLOAD_OUTPUT_KEY_SET = frozenset(REGISTERED_DOWNLOAD_OUTPUT_KEYS)


def _code_returns_registration_keys(code: str) -> bool:
    """True when a top-level `return`/binding emits a dict literal carrying any
    execution-layer-owned registration key; writing those keys self-certifies a
    download the runtime never observed."""
    try:
        tree = ast.parse(textwrap.dedent(code).strip() or "pass")
    except SyntaxError:
        return False
    for node in _iter_top_level_scope(tree.body):
        if isinstance(node, ast.Return) and node.value is not None:
            if _dict_keys(node.value) & _REGISTERED_DOWNLOAD_OUTPUT_KEY_SET:
                return True
        if isinstance(node, ast.Assign):
            if _dict_keys(node.value) & _REGISTERED_DOWNLOAD_OUTPUT_KEY_SET:
                return True
    return False


def _artifact_declares_registration_keys(artifact: Mapping[str, Any]) -> bool:
    for field_name in ("claimed_outcomes", "terminal_verifier_expectations"):
        for row in _artifact_rows(artifact.get(field_name)):
            for path in _artifact_goal_value_paths(row.get("goal_value_paths")):
                head = path.split(".", 1)[0].split("[", 1)[0].strip()
                if head in _REGISTERED_DOWNLOAD_OUTPUT_KEY_SET:
                    return True
    return False


def _is_download_intent(artifact: Mapping[str, Any], code: str) -> bool:
    """Disjoint from extraction-intent (`goal_value_paths` on non-registration keys):
    a block is download-intent when it claims a download, captures one in a `with` block
    (`page.expect_download()` or an `expect_event("download")` capture), self-asserts a registration
    key in a top-level dict, or declares a registration key as a goal path."""
    if not code.strip():
        return False
    return (
        code_uses_download_claim(code)
        or code_captures_download(code)
        or _code_returns_registration_keys(code)
        or _artifact_declares_registration_keys(artifact)
    )


def _code_artifact_metadata_shape_errors(
    label: str,
    artifact: Mapping[str, Any],
    *,
    reject_unfilled_goal_value_paths: bool = False,
) -> list[str]:
    """Return every shape violation for one artifact; the caller aggregates them."""
    errors: list[str] = []
    criteria_rows = _artifact_rows(artifact.get("completion_criteria"))
    terminal_criterion_ids = {
        str(row.get("id") or "").strip()
        for row in criteria_rows
        if row.get("terminal") is True or str(row.get("level") or "").strip() == "terminal"
    } - {""}
    # Populated while validating claimed outcomes, then used by terminal
    # verifier expectations below to require goal paths for terminal claims.
    terminal_claim_ids: set[str] = set()
    for field_name in ("claimed_outcomes", "terminal_verifier_expectations"):
        for index, row in enumerate(_artifact_rows(artifact.get(field_name))):
            schema = row.get("extraction_schema")
            if (
                isinstance(schema, str)
                and schema.strip()
                and not str(row.get("extraction_schema_provenance") or "").strip()
            ):
                errors.append(
                    f"Artifact metadata for `{label}` `{field_name}` entry {index} with `extraction_schema` "
                    "requires explicit `extraction_schema_provenance`."
                )
    for field_name, ref_key in (("evidence_refs", "evidence_ref"), ("observation_refs", "observation_ref")):
        for index, ref in enumerate(_artifact_rows(artifact.get(field_name))):
            if not str(ref.get(ref_key) or "").strip():
                errors.append(f"Artifact metadata for `{label}` `{field_name}` entry {index} requires `{ref_key}`.")
            if not any(str(ref.get(key) or "").strip() for key in ("claim_id", "dependency_id", "criterion_id")):
                errors.append(f"Artifact metadata for `{label}` `{field_name}` entry {index} requires a scoped id.")
            status = str(ref.get("status") or "").strip()
            if ref.get("checkpoint_next_mode") == "advance" and status != "diagnostic_only":
                errors.append(
                    f"Artifact metadata for `{label}` `{field_name}` entry {index} has "
                    "`checkpoint_next_mode=advance`; it must stay `diagnostic_only`."
                )
            if ref.get("checkpoint_next_mode") == "stop" and status not in {"observed_not_verified", "diagnostic_only"}:
                errors.append(
                    f"Artifact metadata for `{label}` `{field_name}` entry {index} has "
                    "`checkpoint_next_mode=stop`; it must remain `observed_not_verified` or `diagnostic_only`."
                )
            if status != "missing" and not str(ref.get("source_tool") or "").strip():
                errors.append(f"Artifact metadata for `{label}` `{field_name}` entry {index} requires `source_tool`.")

    for index, claim in enumerate(_artifact_rows(artifact.get("claimed_outcomes"))):
        claim_id = str(claim.get("id") or "").strip()
        if not _artifact_string_list(claim.get("depends_on")):
            errors.append(f"Artifact metadata claim `{claim_id or index}` for `{label}` requires `depends_on`.")
        claim_criteria = _artifact_string_list(claim.get("covered_criteria")) or _artifact_string_list(
            claim.get("criteria_ids")
        )
        claim_goal_value_paths = (
            _artifact_goal_value_paths(claim.get("goal_value_paths"))
            if reject_unfilled_goal_value_paths
            else _artifact_string_list(claim.get("goal_value_paths"))
        )
        if not claim_criteria:
            errors.append(f"Artifact metadata claim `{claim_id}` for `{label}` requires covered criterion ids.")
        if set(claim_criteria) & terminal_criterion_ids:
            if claim_id:
                terminal_claim_ids.add(claim_id)
            if reject_unfilled_goal_value_paths and _artifact_has_unfilled_goal_value_path(
                claim.get("goal_value_paths")
            ):
                errors.append(
                    f"Artifact metadata claim `{claim_id or index}` for `{label}` has unfilled "
                    "`goal_value_paths`; replace `<fill...>` placeholders with output JSON paths."
                )
            elif not claim_goal_value_paths:
                errors.append(
                    f"Artifact metadata claim `{claim_id or index}` for `{label}` covers a terminal criterion "
                    "and requires `goal_value_paths`."
                )
        claim_evidence_refs = _artifact_string_list(claim.get("evidence_refs"))
        claim_observation_refs = _artifact_string_list(claim.get("observation_refs"))
        if claim.get("status") == "satisfied" and not claim_evidence_refs:
            errors.append(
                f"Artifact metadata claim `{claim_id}` for `{label}` is `satisfied` but has no "
                "claim-scoped `evidence_refs`."
            )
        if claim.get("status") != "missing" and not claim_evidence_refs and not claim_observation_refs:
            errors.append(
                f"Artifact metadata claim `{claim_id}` for `{label}` requires claim-scoped "
                "`evidence_refs` or `observation_refs` unless status is `missing`."
            )

    for dependency in _artifact_rows(artifact.get("page_dependencies")):
        dependency_id = str(dependency.get("id") or "").strip()
        dependency_evidence_refs = _artifact_string_list(dependency.get("evidence_refs"))
        dependency_observation_refs = _artifact_string_list(dependency.get("observation_refs"))
        if dependency.get("status") == "satisfied" and not dependency_evidence_refs:
            errors.append(
                f"Artifact metadata dependency `{dependency_id}` for `{label}` is `satisfied` but has no "
                "dependency-scoped `evidence_refs`."
            )
        if dependency.get("status") != "missing" and not dependency_evidence_refs and not dependency_observation_refs:
            errors.append(
                f"Artifact metadata dependency `{dependency_id}` for `{label}` requires scoped "
                "`evidence_refs` or `observation_refs` unless status is `missing`."
            )

    for index, expectation in enumerate(_artifact_rows(artifact.get("terminal_verifier_expectations"))):
        expectation_id = str(expectation.get("id") or "").strip()
        expectation_criteria = _artifact_string_list(expectation.get("criteria_ids"))
        expectation_claims = _artifact_string_list(expectation.get("claimed_outcome_ids"))
        expectation_goal_value_paths = (
            _artifact_goal_value_paths(expectation.get("goal_value_paths"))
            if reject_unfilled_goal_value_paths
            else _artifact_string_list(expectation.get("goal_value_paths"))
        )
        if not expectation_criteria and not expectation_claims:
            errors.append(
                f"Artifact metadata terminal verifier expectation `{expectation_id or index}` for `{label}` "
                "requires `criteria_ids` or `claimed_outcome_ids`."
            )
        if set(expectation_criteria) & terminal_criterion_ids or set(expectation_claims) & terminal_claim_ids:
            if reject_unfilled_goal_value_paths and _artifact_has_unfilled_goal_value_path(
                expectation.get("goal_value_paths")
            ):
                errors.append(
                    f"Artifact metadata terminal verifier expectation `{expectation_id or index}` for `{label}` "
                    "has unfilled `goal_value_paths`; replace `<fill...>` placeholders with output JSON paths."
                )
            elif not expectation_goal_value_paths:
                errors.append(
                    f"Artifact metadata terminal verifier expectation `{expectation_id or index}` for `{label}` "
                    "requires `goal_value_paths` for terminal criteria."
                )

    for index, observation in enumerate(_artifact_rows(artifact.get("exploration_observations"))):
        if observation.get("status") != "observed_not_verified":
            errors.append(
                f"Artifact metadata for `{label}` exploration observation {index} must be marked "
                "`observed_not_verified` until authored execution and terminal verification pass."
            )
        if observation.get("checkpoint_next_mode") == "advance":
            errors.append(
                f"Artifact metadata for `{label}` exploration observation {index} cannot carry "
                "`checkpoint_next_mode=advance`; record that as `diagnostic_only` evidence instead."
            )
    return errors


def _artifact_rows(value: Any) -> list[Mapping[str, Any]]:
    return [row for row in value if isinstance(row, Mapping)] if isinstance(value, list) else []


def _first_artifact_goal_value_paths(value: Any) -> list[str]:
    # Best-effort default propagation: preserve the first explicit contract
    # instead of inventing a union that may mix unrelated output shapes.
    for row in _artifact_rows(value):
        paths = _artifact_goal_value_paths(row.get("goal_value_paths"))
        if paths:
            return paths
    return []


def _artifact_goal_value_paths(value: Any) -> list[str]:
    # Keep in sync with blockers._metadata_goal_value_paths; duplicated locally
    # so authoring validation does not depend on runtime blocker helpers.
    return [path for path in _artifact_string_list(value) if not _is_unfilled_artifact_placeholder(path)]


def _artifact_has_unfilled_goal_value_path(value: Any) -> bool:
    return any(_is_unfilled_artifact_placeholder(path) for path in _artifact_string_list(value))


def _is_unfilled_artifact_placeholder(value: str) -> bool:
    return value.casefold().startswith("<fill")


def _artifact_string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item).strip() for item in value if str(item).strip()]


def _missing_scouted_rung_violation_text(artifact: str) -> str:
    return "The persisted draft is missing scouted rung(s). " + artifact


PersistenceDisposition = Literal["staged", "staged_auto_apply"]

# Both values are staged: a write is never persisted at tool time, and the turn can still decline to
# apply it. ``staged_auto_apply`` reports only that the chat opted into auto-apply; an unknown setting
# is ``staged``.
_PERSISTENCE_MESSAGES: dict[PersistenceDisposition, str] = {
    "staged": (
        "Staged as a proposal for review. Accepting it makes this version the saved workflow; "
        "discarding it keeps the current one."
    ),
    "staged_auto_apply": (
        "Staged as a proposal. This chat accepts proposals automatically, so this one becomes the saved "
        "workflow at the end of the turn if the turn finishes cleanly and the change is fully verified. "
        "Otherwise it stays staged for review."
    ),
}


READINESS_WAIT_ADVISORY_REASON_CODE = "code_block_readiness_wait_advisory"
# A nested `global` fails every run, but the run reports NameError at the use site and cannot
# report that the block body is compiled inside a wrapper function the author never sees.
WRAPPER_SCOPE_ADVISORY_REASON_CODE = "code_block_wrapper_scope_advisory"


def persistence_disposition(ctx: AgentContext) -> PersistenceDisposition:
    return "staged_auto_apply" if ctx.auto_accept is True else "staged"


def carry_author_time_findings(update_result: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    """The combined update-and-run tool returns the run's result, not the update's, so what the
    update said about the staged draft reaches the model only if it is carried across."""
    update_data = update_result.get("data")
    if not isinstance(update_data, dict):
        return result
    carried = {
        key: update_data[key]
        for key in (
            "findings",
            "stored_code",
            "stored_code_withheld",
            "dropped_prior_blocks",
            "block_type_changes",
            "dropped_next_block_links",
            "stored_goal_kept",
            "stored_goal_kept_message",
            "stored_goal_dropped",
            "stored_goal_dropped_message",
            "completion_contract_kept",
            "completion_contract_kept_message",
            "completion_contract_dropped",
            "completion_contract_dropped_message",
            "stored_notes_kept",
            "stored_notes_kept_message",
            "stored_notes_dropped",
            "stored_notes_dropped_text",
            "stored_notes_dropped_message",
            "stored_sensitivity_kept",
            "stored_sensitivity_kept_message",
            "connection_resolution",
            "persistence",
            "persistence_message",
            "google_sheet_tab_resolution",
        )
        if update_data.get(key)
    }
    if not carried:
        return result
    data = result.get("data")
    if not isinstance(data, dict):
        data = {}
        result["data"] = data
    for key, value in carried.items():
        data.setdefault(key, value)
    return result


def _author_time_findings(
    *,
    schema_incompatibility: SchemaIncompatibility | None,
    metadata_violations: Sequence[str],
    code_block_diagnostics: Mapping[CodeBlockPreflightDiagnostic, list[str]] | None = None,
    scanner_diagnostics: Mapping[str, list[str]] | None = None,
) -> list[dict[str, Any]]:
    """Non-blocking labels on a draft that persisted anyway. Each entry needs a reason a
    test-run would not surface it; anything a run reveals belongs in the run, not here."""
    findings: list[dict[str, Any]] = []
    # An edited schema field that binds to nothing does not fail the run: the run succeeds and
    # silently omits the field, so only the known output contract can say it can never bind.
    if schema_incompatibility is not None:
        findings.append(
            {
                "reason_code": SCHEMA_INCOMPATIBILITY_REASON_CODE,
                "summary": render_schema_incompatibility_user_reason(schema_incompatibility),
                "schema_incompatibility": schema_incompatibility.to_summary_dict(),
            }
        )
    # The normalizer rewrites what it can; the residue names metadata the authored artifact
    # never declared, which a run cannot report because it never had the field to produce.
    if metadata_violations:
        findings.append(
            {
                "reason_code": "code_artifact_metadata_incomplete",
                "summary": "\n".join(str(violation) for violation in metadata_violations),
            }
        )
    # Neither defect is visible to a green test-run: a contentless readiness wait passes whenever the
    # page happens to settle, and a write-only wrapper-scope `global` silently drops the update.
    summaries_by_reason_code: dict[str, list[str]] = {}
    for diagnostic, labels in (code_block_diagnostics or {}).items():
        reason_code = (
            WRAPPER_SCOPE_ADVISORY_REASON_CODE
            if diagnostic.code == WRAPPER_SCOPE_GLOBAL_REASON_CODE
            else READINESS_WAIT_ADVISORY_REASON_CODE
        )
        summaries_by_reason_code.setdefault(reason_code, []).append(
            f"Code blocks {', '.join(f'`{label}`' for label in labels)}: {diagnostic.message}"
        )
    for reason_code, summaries in summaries_by_reason_code.items():
        findings.append({"reason_code": reason_code, "summary": "\n".join(summaries)})
    # A scanner-flagged pattern is invisible to a test-run by construction: the code runs and
    # succeeds — that is exactly what makes the flagged behavior worth a warning to the author.
    if scanner_diagnostics:
        findings.append(
            {
                "reason_code": "code_block_scanner_advisory",
                "summary": "\n".join(
                    f"Code blocks {', '.join(f'`{label}`' for label in labels)}: {message}"
                    for message, labels in scanner_diagnostics.items()
                ),
            }
        )
    return findings


def strip_ember_yaml_headers(workflow_yaml: str | None) -> str | None:
    if not workflow_yaml:
        return workflow_yaml
    try:
        data = safe_load_no_dates(workflow_yaml)
        if not isinstance(data, dict):
            return None
        if strip_private_workflow_settings(data):
            return dump_workflow_yaml(data)
        return workflow_yaml
    except Exception:  # noqa: BLE001 - PyYAML constructors can raise non-YAML exceptions.
        return None


# Studio always leaves out enable_self_healing, and leaves out code_version only when it is unset, so a submitted
# canvas without them takes the known source's value rather than the saved row's.
CANVAS_SETTINGS_FROM_SOURCE = frozenset({"code_version", "enable_self_healing"})


def ember_workflow_yaml_matches(
    submitted_yaml: str | None,
    *known_sources: str | None,
    inherited_proxy_location: ProxyLocationInput = None,
    inherited_code_version: int | None = None,
    inherited_settings: Mapping[str, object] | None = None,
    title_exempt_source: str | None = None,
) -> bool:
    submitted_yaml = strip_ember_yaml_headers(submitted_yaml)
    if not submitted_yaml:
        return False
    submitted_inherited_settings = {
        key: value for key, value in (inherited_settings or {}).items() if key not in CANVAS_SETTINGS_FROM_SOURCE
    }
    try:
        sources = ((title_exempt_source, True), *((known, False) for known in known_sources))
        for source, title_exempt in sources:
            sanitized_source = strip_ember_yaml_headers(source)
            if not sanitized_source:
                continue
            source_canvas = _normalized_canvas_for_proposal_restore(
                sanitized_source,
                inherited_code_version=inherited_code_version,
                inherited_proxy_location=inherited_proxy_location,
                inherited_settings=inherited_settings,
            )
            submitted_with_notes, _, _ = carry_block_notes_from_versions(submitted_yaml, sanitized_source, None)
            submitted_canvas = _normalized_canvas_for_proposal_restore(
                submitted_with_notes,
                inherited_code_version=source_canvas.code_version,
                inherited_enable_self_healing=source_canvas.enable_self_healing,
                inherited_proxy_location=inherited_proxy_location,
                inherited_settings=submitted_inherited_settings,
            )
            if title_exempt:
                submitted_canvas.title = source_canvas.title
            # Saved YAML leaves out permissive, and a sensitivity that the submitted YAML leaves out is not a change.
            sensitivities: dict[str, WorkflowParameterSensitivity] = {}
            for canvas in (source_canvas, submitted_canvas):
                for parameter in canvas.workflow_definition.parameters:
                    if isinstance(parameter, WorkflowParameterYAML):
                        known = sensitivities.get(parameter.key, WorkflowParameterSensitivity.PERMISSIVE)
                        sensitivities[parameter.key] = parameter.sensitivity = parameter.sensitivity or known
            if submitted_canvas == source_canvas:
                return True
    except Exception:  # noqa: BLE001 - Normalization reparses YAML with the same constructor failures.
        return False
    return False


EMBER_TEST_CANVAS_FINGERPRINT_DOMAIN = b"skyvern.copilot_test_canvas_fingerprint.v1\0"


def ember_canvas_fingerprints(
    workflow_yaml: str | None,
    *,
    inherited_proxy_location: ProxyLocationInput = None,
    inherited_code_version: int | None = None,
    editor_settings_digest: str | None = None,
) -> tuple[str, ...]:
    """Every digest this canvas may be stored under, the one to store now first; empty for a canvas that has none."""
    sanitized = strip_ember_yaml_headers(workflow_yaml)
    if not sanitized:
        return ()
    try:
        canvas = _normalized_canvas_for_proposal_restore(
            sanitized,
            inherited_code_version=inherited_code_version,
            inherited_proxy_location=inherited_proxy_location,
        )
        # Settings come from the raw YAML because stripping masks header values and drops the other private fields.
        # sort_keys because the comparator above compares models, so dict-valued fields must not hash by key order.
        canonical_json = json.dumps(
            {
                # Only fields the canvas sets, so a deploy that adds a defaulted model field keeps an unchanged canvas's
                # digest while an explicit null (which clears an inherited value) still differs from an omitted field.
                "canvas": canvas.model_dump(mode="json", exclude_unset=True),
                "private_settings": private_workflow_settings_from_yaml(workflow_yaml),
                # Studio withholds private settings from workflow_yaml and sends only their digest.
                "editor_settings_digest": editor_settings_digest,
            },
            sort_keys=True,
        )
    except Exception:  # noqa: BLE001 - Normalization reparses YAML with the same constructor failures.
        return ()
    # Keyed because the digest is stored with the turn outcome (and copied to the warehouse) and covers raw header values.
    return stored_digests(SigningScope.api_only, EMBER_TEST_CANVAS_FINGERPRINT_DOMAIN + canonical_json.encode())


def proposal_restore_inherited_settings(saved: Workflow) -> dict[str, object]:
    # Studio shows and sends a null saved cache key as "default".
    return {**inherited_workflow_settings(saved), "cache_key": saved.cache_key or "default"}


@runtime_checkable
class _ParameterKeyedBlock(Protocol):
    parameter_keys: list[str] | None


def _normalized_canvas_for_proposal_restore(
    workflow_yaml: str,
    *,
    inherited_code_version: int | None = None,
    inherited_enable_self_healing: bool | None = None,
    inherited_proxy_location: ProxyLocationInput = None,
    inherited_settings: Mapping[str, object] | None = None,
) -> WorkflowCreateYAMLRequest:
    """Normalize editor-only empty code outlines before comparing canvas custody.

    The editor submits ``steps: []`` while a persisted code block round-trips that
    same absence as ``steps: null``. Both execute identically, so this representational
    difference must not make an unchanged canonical canvas suppress proposal recovery.
    """
    normalized = _normalize_ember_yaml(workflow_yaml)
    # Filled before the normalization below, whose assignments would mark every field as set.
    normalized = normalized.model_copy(
        update={
            key: value
            for key, value in (inherited_settings or {}).items()
            if workflow_setting_inherits(normalized, key)
        }
    )
    normalized.webhook_callback_url = normalized.webhook_callback_url or None
    normalized.description = normalized.description or None
    normalized.proxy_location = resolve_proxy_location(normalized, inherited_proxy_location)
    normalized.extra_http_headers = None
    normalized.cdp_connect_headers = None
    normalized.mask_secrets = bool(normalized.mask_secrets)
    if normalized.code_version is None:
        normalized.code_version = inherited_code_version
    if normalized.enable_self_healing is None:
        normalized.enable_self_healing = inherited_enable_self_healing
    # The editor saves a canvas as definition version 2: its blocks linked in run order, then the finally block, which
    # runs on its own, unlinked. A version-1 draft runs its top-level blocks in list order, so it is put in that form
    # and repaired as a version-2 canvas is.
    definition = normalized.workflow_definition
    if (definition.version or 1) < 2:
        definition.version = 2
        chain = [block for block in definition.blocks if block.label != definition.finally_block_label]
        for block, following in zip(chain, [*chain[1:], None]):
            block.next_block_label = following.label if following else None
        definition.blocks = chain + [
            block for block in definition.blocks if block.label == definition.finally_block_label
        ]
        _repair_next_block_label_chain(definition.blocks, finally_block_label=definition.finally_block_label)

    def normalize_blocks(blocks: Sequence[BLOCK_YAML_SUBCLASSES]) -> None:
        for block in blocks:
            block.notes = block.notes or None
            block.trailing_notes = block.trailing_notes or None
            block.description = block.description or None
            # The editor sends parameter_keys: [] on every block and the converter reads [] and null alike.
            if isinstance(block, _ParameterKeyedBlock):
                block.parameter_keys = block.parameter_keys or None
            if isinstance(block, CodeBlockYAML):
                block.steps = block.steps or None
            elif isinstance(block, (ForLoopBlockYAML, WhileLoopBlockYAML)) and block.loop_blocks:
                normalize_blocks(block.loop_blocks)

    normalize_blocks(normalized.workflow_definition.blocks)
    return normalized


EMBER_PROPOSAL_HEADER_DIGEST_DOMAIN = b"skyvern.copilot_proposal_extra_http_headers.v1\0"


def _proposal_workflow_fingerprints(workflow: Workflow) -> tuple[str, ...]:
    """Every fingerprint this workflow may be stored under, the one to store now first."""
    data = workflow.model_dump(mode="json")
    if "cdp_connect_headers" in data:
        data["cdp_connect_headers"] = None
    if "extra_http_headers" not in data:
        return (workflow_content_fingerprint(data),)
    # Serialization masks literal values, so a header-only rotation is hashed from the attribute. The fingerprint
    # reaches clients, so the header map enters it as a keyed digest that cannot be checked against guesses.
    headers = workflow.extra_http_headers or None
    variants: tuple[object, ...] = (headers,)
    if headers:
        message = EMBER_PROPOSAL_HEADER_DIGEST_DOMAIN + json.dumps(headers, sort_keys=True).encode()
        # The raw headers come last: fingerprints stored before the keyed digest used them.
        variants = (*stored_digests(SigningScope.api_only, message), headers)
    return tuple(workflow_content_fingerprint({**data, "extra_http_headers": variant}) for variant in variants)


def proposal_workflow_fingerprint(workflow: Workflow) -> str:
    return _proposal_workflow_fingerprints(workflow)[0]


def proposal_workflow_fingerprint_matches(workflow: Workflow, fingerprint: str) -> bool:
    # The oldest fingerprints hashed the raw extra HTTP headers together with the masked CDP map.
    legacy = workflow.model_dump(mode="json")
    if "extra_http_headers" in legacy:
        legacy["extra_http_headers"] = workflow.extra_http_headers
    return fingerprint in (*_proposal_workflow_fingerprints(workflow), workflow_content_fingerprint(legacy))


async def proposal_is_displayable(proposal: object, workflow_permanent_id: str, organization_id: str) -> bool:
    if not isinstance(proposal, dict):
        return False
    metadata = ember_proposal_metadata(proposal)
    if metadata is None:
        return True
    canonical = await app.DATABASE.workflows.get_workflow_by_permanent_id(
        workflow_permanent_id=workflow_permanent_id,
        organization_id=organization_id,
    )
    return canonical is not None and proposal_workflow_fingerprint_matches(canonical, metadata.canonical_fingerprint)


def private_workflow_settings_from_proposal(proposal: dict[str, Any]) -> dict[str, Any]:
    private_settings = proposal.get(EMBER_PRIVATE_SETTINGS_KEY)
    proposal_yaml = proposal.get(EMBER_PROPOSAL_YAML_KEY)
    submitted = submitted_private_workflow_settings(
        private_settings if isinstance(private_settings, dict) else {},
        private_workflow_settings_from_yaml(proposal_yaml if isinstance(proposal_yaml, str) else None),
    )
    if isinstance(private_settings, dict):
        submitted.update(
            {
                key: value
                for key, value in private_settings.items()
                if key in ("extra_http_headers", "cdp_connect_headers")
            }
        )
    return submitted


ProposalAdoptionOutcome = Literal[
    "adopted", "cleared", "kept", "metadata_invalid", "claimed", "canonical_fingerprint_mismatch", "read_failed"
]


async def _stored_candidate_proposal(ctx: EmberContext) -> dict[str, Any] | None:
    if not ctx.workflow_copilot_chat_id:
        return None
    chat = await app.DATABASE.workflow_params.get_ember_chat_by_id(
        organization_id=ctx.organization_id,
        workflow_copilot_chat_id=ctx.workflow_copilot_chat_id,
    )
    if chat is None or chat.workflow_permanent_id != ctx.workflow_permanent_id:
        return None
    proposal = chat.proposed_workflow
    return proposal if isinstance(proposal, dict) else None


def proposal_canvas_rename(
    canvas_yaml: str | None, proposal_yaml: str | None, saved_title: str | None
) -> tuple[str, str] | None:
    canvas_title = workflow_yaml_title(canvas_yaml)
    proposal_title = workflow_yaml_title(proposal_yaml)
    if (
        canvas_title
        and proposal_title
        and canvas_title not in DEFAULT_WORKFLOW_TITLES
        and canvas_title not in (proposal_title, saved_title)
    ):
        return proposal_title, canvas_title
    return None


def resolve_revision_title(
    title: str,
    *,
    canonical_title: str | None,
    opening_title: str | None,
    canvas_rename: tuple[str, str] | None,
) -> str:
    # A rename saved since the turn opened outranks the title the proposal froze. Otherwise an unsaved canvas
    # rename replaces a title the model kept from the proposal or the saved row, since the model never saw it.
    if opening_title is not None and canonical_title and canonical_title != opening_title:
        return canonical_title
    if canvas_rename is not None and title in (canvas_rename[0], opening_title):
        return canvas_rename[1]
    return title


def shown_proposal_yaml(proposal: dict[str, Any], workflow_yaml: str) -> str:
    """The proposal's YAML with the input sensitivities of its definition, which the YAML can leave out."""
    return fill_input_sensitivities_in_yaml(workflow_yaml, named_input_sensitivities(proposal))[0]


async def _validated_pending_workflow_proposal(
    ctx: EmberContext,
    *,
    required_workflow_run_id: str | None = None,
) -> tuple[dict[str, Any], str] | None:
    proposal = await _stored_candidate_proposal(ctx)
    if proposal is None:
        return None
    metadata = ember_proposal_metadata(proposal)
    if metadata is not None:
        # The token records the revision this turn observed, not the one it adopted. A turn that
        # declines the candidate's content still has to supersede it when the model authors an edit,
        # so every early return below this point keeps the token.
        ctx.proposal_owner_turn_id = metadata.owner_turn_id
        ctx.proposal_revision = metadata.revision
        ctx.proposal_adopted = False
        ctx.proposal_canonical_fingerprint = metadata.canonical_fingerprint
    if required_workflow_run_id is not None and (
        metadata is None or metadata.workflow_run_id != required_workflow_run_id
    ):
        LOG.info(
            "ember_pending_proposal_restore_rejected",
            reason="associated_run_mismatch",
            workflow_permanent_id=ctx.workflow_permanent_id,
            required_workflow_run_id=required_workflow_run_id,
            proposal_workflow_run_id=metadata.workflow_run_id if metadata is not None else None,
        )
        return None
    canonical: Workflow | None = None
    if metadata is not None:
        canonical = await app.DATABASE.workflows.get_workflow_by_permanent_id(
            workflow_permanent_id=ctx.workflow_permanent_id,
            organization_id=ctx.organization_id,
        )
        if canonical is None or not proposal_workflow_fingerprint_matches(canonical, metadata.canonical_fingerprint):
            LOG.info(
                "ember_pending_proposal_restore_rejected",
                reason="canonical_fingerprint_mismatch",
                workflow_permanent_id=ctx.workflow_permanent_id,
                expected_canonical_fingerprint=metadata.canonical_fingerprint,
                observed_canonical_fingerprint=proposal_workflow_fingerprint(canonical)
                if canonical is not None
                else None,
            )
            return None
    workflow_yaml = proposal.get(EMBER_PROPOSAL_YAML_KEY)
    if not isinstance(workflow_yaml, str) or not workflow_yaml:
        return None
    sanitized_yaml = strip_ember_yaml_headers(workflow_yaml)
    if sanitized_yaml is None:
        return None
    shown_yaml = shown_proposal_yaml(proposal, sanitized_yaml)
    # An explicit canvas edit remains the model's input to the normal update tool, so restore only over the
    # saved canvas or the same pending proposal.
    saved = canonical or ctx.saved_workflow
    # Only the proposal comparison ignores the root title, so a canvas renamed after the proposal still restores it.
    # The saved canvas keeps the title check, or a renamed canvas with its blocks deleted would restore.
    if ctx.workflow_yaml and not ember_workflow_yaml_matches(
        ctx.workflow_yaml,
        saved_workflow_canvas(ctx, saved),
        title_exempt_source=shown_yaml,
        inherited_proxy_location=canonical.proxy_location if canonical is not None else None,
        inherited_code_version=canonical.code_version if canonical is not None else None,
        inherited_settings=proposal_restore_inherited_settings(saved) if saved is not None else None,
    ):
        LOG.info(
            "ember_pending_proposal_restore_rejected",
            reason="canvas_custody_mismatch",
            workflow_permanent_id=ctx.workflow_permanent_id,
        )
        ctx.canvas_rejected_proposal_yaml = shown_yaml
        return None
    ctx.proposal_canvas_rename = (
        proposal_canvas_rename(ctx.workflow_yaml, sanitized_yaml, saved.title if saved is not None else None)
        or ctx.proposal_canvas_rename
    )
    LOG.info(
        "ember_pending_proposal_restored",
        workflow_permanent_id=ctx.workflow_permanent_id,
        proposal_revision=metadata.revision if metadata is not None else None,
        proposal_owner_turn_id=metadata.owner_turn_id if metadata is not None else None,
        canonical_fingerprint=metadata.canonical_fingerprint if metadata is not None else None,
    )
    return proposal, sanitized_yaml


_PROXY_LOCATION_ADAPTER = TypeAdapter(WorkflowCreateYAMLRequest.model_fields["proxy_location"].annotation)


def _effective_private_setting(name: str, value: object) -> object:
    # Accept reads a null header map as {} and an empty string as unset, and validates proxy spellings the way
    # canvas custody does.
    if name in ("extra_http_headers", "cdp_connect_headers"):
        return value or {}
    if name != "proxy_location":
        return value or None
    if value is None:
        return None
    canonical = {"proxy_location": value}
    _canonicalize_ember_proxy_location(canonical)
    try:
        return _PROXY_LOCATION_ADAPTER.validate_python(canonical["proxy_location"])
    except ValidationError:
        return value


def _written_private_setting(name: str, value: object) -> object:
    # Equal effective headers can still differ in written keys: an unbound mask is an explicit entry Accept resolves.
    value = _effective_private_setting(name, value)
    if isinstance(value, dict) and name in ("extra_http_headers", "cdp_connect_headers"):
        return dict.fromkeys(value, SECRET_HEADER_MASK)
    return value


def _effective_private_settings(*sources: Mapping[str, object]) -> dict[str, object]:
    # The first source that names a setting wins; Accept fills settings the proposal omits from the saved workflow.
    return {
        name: _effective_private_setting(name, next((source[name] for source in sources if name in source), None))
        for name in PRIVATE_WORKFLOW_SETTINGS_FIELDS
    }


async def _parse_stored_candidate(
    ctx: EmberContext, proposal: dict[str, Any], restored_yaml: str, saved: Workflow | None
) -> Workflow:
    if "workflow_definition" in proposal:
        workflow = Workflow.model_validate(proposal)
        # A proposal froze its title in an earlier turn, so a rename saved between the two outranks
        # it, the same way the YAML-only branch below resolves against the live row.
        if ctx.opening_workflow_title and ctx.opening_workflow_title not in DEFAULT_WORKFLOW_TITLES:
            workflow.title = ctx.opening_workflow_title
        authored = _normalize_ember_yaml(restored_yaml)
        if "max_elapsed_time_minutes" in authored.model_fields_set:
            workflow.max_elapsed_time_minutes = authored.max_elapsed_time_minutes
        if (
            "max_elapsed_time_minutes" not in authored.model_fields_set
            and workflow.max_elapsed_time_minutes is None
            and saved is not None
        ):
            workflow.max_elapsed_time_minutes = saved.max_elapsed_time_minutes
        workflow.extra_http_headers = merge_extra_http_headers(
            authored, saved.extra_http_headers if saved is not None else None
        )
        workflow.cdp_connect_headers = resolve_cdp_connect_headers(
            authored, saved.cdp_connect_headers if saved is not None else None
        )
        workflow.proxy_location = resolve_proxy_location(authored, saved.proxy_location if saved is not None else None)
        workflow.totp_identifier = resolve_totp_identifier(
            authored, saved.totp_identifier if saved is not None else None
        )
        workflow.totp_verification_url = resolve_totp_verification_url(
            authored, saved.totp_verification_url if saved is not None else None
        )
        workflow.webhook_callback_url = resolve_webhook_callback_url(
            authored, saved.webhook_callback_url if saved is not None else None
        )
    else:
        # Older proposals persisted only YAML.
        workflow = await _process_workflow_yaml(
            workflow_id=ctx.workflow_id,
            workflow_permanent_id=ctx.workflow_permanent_id,
            organization_id=ctx.organization_id,
            workflow_yaml=restored_yaml,
            settings_fallback_yaml=ctx.persisted_workflow_yaml,
            prefer_live_title=True,
        )
    return workflow


class _CandidatePrivateSettings(NamedTuple):
    proposal: dict[str, Any]
    authored: dict[str, Any]
    effective: dict[str, Any]

    def overlay(self, stored_yaml: str) -> str:
        if not self.effective:
            return stored_yaml
        return dump_workflow_yaml({**safe_load_no_dates(stored_yaml), **self.effective})

    def own_and_turn_effective(
        self, turn_settings: dict[str, Any], stored_document: Mapping[str, object], saved: Workflow | None
    ) -> tuple[dict[str, object], dict[str, object]]:
        # Serialization masks CDP headers, so the saved side takes its real header maps from the row itself.
        saved_settings = (
            {**submitted_private_workflow_settings(saved.model_dump(mode="json")), **inherited_header_settings(saved)}
            if saved is not None
            else {}
        )
        own = merge_private_workflow_settings(
            self.proposal, inherited_settings=inherited_header_settings(saved) if saved is not None else None
        )
        return (
            _effective_private_settings(own, stored_document, saved_settings),
            _effective_private_settings(turn_settings, stored_document, saved_settings),
        )


def _candidate_private_settings(
    proposal: dict[str, Any], request_settings: dict[str, Any], saved: Workflow | None
) -> _CandidatePrivateSettings:
    proposal_settings = private_workflow_settings_from_proposal(proposal)
    # Keep unresolved masks in the authored snapshot for Accept to resolve against the saved workflow.
    proposal_settings = merge_private_workflow_settings(proposal_settings, inherited_settings=proposal_settings)
    authored = submitted_private_workflow_settings(proposal_settings, request_settings)
    for name in ("extra_http_headers", "cdp_connect_headers"):
        headers = request_settings.get(name)
        prior_headers = proposal_settings.get(name)
        if isinstance(headers, dict) and isinstance(prior_headers, dict):
            authored[name] = merge_masked_headers(headers, {**headers, **prior_headers})
    effective = merge_private_workflow_settings(
        proposal_settings,
        request_settings,
        inherited_settings=inherited_header_settings(saved) if saved is not None else None,
    )
    return _CandidatePrivateSettings(proposal_settings, authored, effective)


def saved_workflow_canvas(ctx: EmberContext, saved: Workflow | None = None) -> str | None:
    """The saved row's canvas: ``persisted_workflow_yaml`` stays None when that row has no blocks."""
    saved = saved or ctx.saved_workflow
    if ctx.persisted_workflow_yaml is not None or saved is None:
        return ctx.persisted_workflow_yaml
    return workflow_to_authoring_yaml(saved)


def _earlier_file_promises(stored: object, workflow_yaml: str | None) -> dict[str, dict[str, Any]]:
    """The file promises of a waiting draft's steps. The other declarations stay behind, because they would grade the
    test runs of a later turn, and so do promises that the draft's own contract lacks, as after a refused edit."""
    return _earlier_promises(draft_declarations(stored, workflow_yaml), stated_promises(workflow_yaml) or ())


async def restore_pending_workflow_proposal(
    ctx: EmberContext,
    *,
    required_workflow_run_id: str | None = None,
) -> None:
    """Restore only the server's pending proposal, optionally constrained to its exact run."""
    ctx.workflow_yaml = strip_ember_yaml_headers(ctx.workflow_yaml)
    if ctx.workflow_yaml is None:
        ctx.workflow_yaml = strip_ember_yaml_headers(ctx.persisted_workflow_yaml)
    if ctx.staged_workflow is not None:
        return
    pending = await _validated_pending_workflow_proposal(ctx, required_workflow_run_id=required_workflow_run_id)
    proposal = pending[0] if pending is not None else {}
    # The later source wins: after a reload the canvas shows the saved workflow, while the chat shows the proposal.
    for version in (ctx.persisted_workflow_yaml, ctx.canvas_rejected_proposal_yaml, ctx.workflow_yaml):
        ctx.input_sensitivities.update(named_input_sensitivities(parse_workflow_yaml(version or "")))
    ctx.input_sensitivities.update(named_input_sensitivities(proposal))
    request_settings = merge_private_workflow_settings(
        ctx.private_workflow_settings, inherited_settings=ctx.private_workflow_settings
    )
    saved = None
    if pending is not None or any(
        isinstance(request_settings.get(name), dict) and SECRET_HEADER_MASK in request_settings[name].values()
        for name in ("extra_http_headers", "cdp_connect_headers")
    ):
        saved = await app.DATABASE.workflows.get_workflow_by_permanent_id(
            workflow_permanent_id=ctx.workflow_permanent_id, organization_id=ctx.organization_id
        )
    settings = _candidate_private_settings(proposal, request_settings, saved)
    proposal_settings, private_settings = settings.proposal, settings.effective
    ctx.authored_private_workflow_settings = settings.authored
    ctx.private_workflow_settings = private_settings
    if pending is None:
        return
    _, sanitized_yaml = pending
    metadata = ember_proposal_metadata(proposal)
    stored_document = safe_load_no_dates(sanitized_yaml)
    restored_yaml = settings.overlay(sanitized_yaml)
    workflow = await _parse_stored_candidate(ctx, proposal, restored_yaml, saved)
    own_effective, effective = settings.own_and_turn_effective(private_settings, stored_document, saved)
    if effective == own_effective:
        # The turn-end publish compares settings as written, so a request value that only echoes the proposal's
        # effective value is recorded as the proposal wrote it.
        for name, value in request_settings.items():
            if _written_private_setting(name, value) != _written_private_setting(name, own_effective.get(name)):
                continue
            if name in proposal_settings:
                ctx.authored_private_workflow_settings[name] = copy.deepcopy(proposal_settings[name])
            else:
                ctx.authored_private_workflow_settings.pop(name, None)
    elif metadata is not None:
        ctx.settings_diverged_proposal_token = (metadata.owner_turn_id, metadata.revision)
        LOG.info(
            "ember_pending_proposal_settings_diverged",
            workflow_permanent_id=ctx.workflow_permanent_id,
            proposal_owner_turn_id=metadata.owner_turn_id,
            proposal_revision=metadata.revision,
            setting_names=sorted(name for name in own_effective if effective[name] != own_effective[name]),
        )
    strip_private_workflow_settings(own_effective)
    strip_private_workflow_settings(effective)
    # Run bind compares staged bytes to stored ones, and the model's next edit re-saves what it sees, so re-dump
    # only when a visible setting changed.
    workflow_yaml = sanitized_yaml if own_effective == effective else strip_ember_yaml_headers(restored_yaml)
    ctx.staged_workflow = workflow
    ctx.staged_workflow_yaml = workflow_yaml
    ctx.workflow_yaml = workflow_yaml
    ctx.last_workflow = workflow
    ctx.last_workflow_yaml = workflow_yaml
    promises = _earlier_file_promises(proposal.get(EMBER_PROPOSAL_CODE_ARTIFACT_METADATA_KEY), workflow_yaml)
    ctx.code_artifact_metadata = promises
    ctx.draft_declared_contract = contract_from_code_artifact_metadata(promises)
    if metadata is not None:
        ctx.proposal_workflow_run_id = metadata.workflow_run_id


async def prior_draft_settings_match_stored_candidate(ctx: EmberContext) -> bool | None:
    """A prior draft parses under this turn's settings, so the stored bytes vouch for it only when those are its own.
    None means no stored candidate built on the current saved workflow could be compared."""
    try:
        proposal = await _stored_candidate_proposal(ctx)
        stored_yaml = strip_ember_yaml_headers(proposal.get(EMBER_PROPOSAL_YAML_KEY)) if proposal is not None else None
        if proposal is None or not isinstance(stored_yaml, str) or not stored_yaml:
            return None
        saved = await app.DATABASE.workflows.get_workflow_by_permanent_id(
            workflow_permanent_id=ctx.workflow_permanent_id, organization_id=ctx.organization_id
        )
        metadata = ember_proposal_metadata(proposal)
        if metadata is not None and (
            saved is None or not proposal_workflow_fingerprint_matches(saved, metadata.canonical_fingerprint)
        ):
            return None
        own, turn = _candidate_private_settings(proposal, {}, saved).own_and_turn_effective(
            ctx.private_workflow_settings, safe_load_no_dates(stored_yaml), saved
        )
    except Exception:
        LOG.warning("ember_prior_draft_settings_check_failed", exc_info=True)
        return None
    return own == turn


async def adopt_stored_workflow_candidate(ctx: EmberContext) -> ProposalAdoptionOutcome:
    """Take the stored candidate's token and bytes together; the caller holds ``ctx.proposal_mutation_lock``."""
    workflow: Workflow | None = None
    workflow_yaml = ""
    code_artifact_metadata: dict[str, dict[str, Any]] = {}
    associations: dict[str, str] = {}
    settings: _CandidatePrivateSettings | None = None
    canonical: Workflow | None = None
    try:
        proposal = await _stored_candidate_proposal(ctx)
        metadata = ember_proposal_metadata(proposal)
        if metadata is not None and metadata.claim_is_live(datetime.now(timezone.utc)):
            return "claimed"
        if proposal is not None and metadata is None:
            return "metadata_invalid"
        if metadata is not None and metadata.owner_turn_id == ctx.turn_id:
            return "kept"
        canonical = await app.DATABASE.workflows.get_workflow_by_permanent_id(
            workflow_permanent_id=ctx.workflow_permanent_id, organization_id=ctx.organization_id
        )
        outcome: ProposalAdoptionOutcome = "cleared"
        stored_yaml = proposal.get(EMBER_PROPOSAL_YAML_KEY) if proposal is not None else None
        if proposal is not None and metadata is not None and isinstance(stored_yaml, str) and stored_yaml:
            if canonical is None or not proposal_workflow_fingerprint_matches(
                canonical, metadata.canonical_fingerprint
            ):
                outcome = "canonical_fingerprint_mismatch"
            else:
                # The candidate's own settings replace this turn's, as if the turn had published it.
                settings = _candidate_private_settings(proposal, {}, canonical)
                workflow = await _parse_stored_candidate(ctx, proposal, settings.overlay(stored_yaml), canonical)
                workflow_yaml = stored_yaml
                stored_metadata = proposal.get(EMBER_PROPOSAL_CODE_ARTIFACT_METADATA_KEY)
                code_artifact_metadata = copy.deepcopy(stored_metadata) if isinstance(stored_metadata, dict) else {}
                associations = runner_code_block_associations(workflow_yaml)
                outcome = "adopted"
    except Exception:
        LOG.warning(
            "ember_stored_candidate_adoption_read_failed",
            workflow_permanent_id=ctx.workflow_permanent_id,
            exc_info=True,
        )
        return "read_failed"

    ctx.proposal_adopted = True
    ctx.proposal_adoptions += 1
    ctx.proposal_owner_turn_id = metadata.owner_turn_id if metadata is not None else None
    ctx.proposal_revision = metadata.revision if metadata is not None else None
    ctx.proposal_canonical_fingerprint = metadata.canonical_fingerprint if metadata is not None else None
    ctx.proposal_workflow_run_id = metadata.workflow_run_id if workflow is not None and metadata is not None else None
    # This turn's own draft is gone, so no turn-end exit may present or re-publish it. The adopted candidate
    # becomes this turn's result only once this turn edits it.
    ctx.has_staged_proposal = False
    ctx.edited_block_labels_this_turn = []
    ctx.last_workflow = None
    ctx.last_workflow_yaml = None
    ctx.last_good_workflow = None
    ctx.last_good_workflow_yaml = None
    ctx.last_failed_workflow_yaml = None
    if settings is not None:
        ctx.authored_private_workflow_settings = settings.authored
        ctx.private_workflow_settings = settings.effective
        ctx.settings_diverged_proposal_token = None
        ctx.workflow_yaml = workflow_yaml
        ctx.input_sensitivities.update(named_input_sensitivities(proposal))
    elif canonical is not None:
        # With no candidate left the saved row is the only source; omitted settings make edits inherit its own.
        ctx.workflow_id = canonical.workflow_id
        ctx.workflow_yaml = workflow_to_authoring_yaml(canonical)
        # That YAML leaves out "permissive", so a mark of the replaced draft would stay.
        ctx.input_sensitivities.update(named_input_sensitivities(canonical.model_dump(mode="json")))
        ctx.authored_private_workflow_settings = {}
        ctx.private_workflow_settings = {}
    else:
        ctx.workflow_yaml = ctx.persisted_workflow_yaml or ""
    ctx.staged_workflow = workflow
    ctx.staged_workflow_yaml = workflow_yaml if workflow is not None else None
    ctx.prior_ember_workflow_yaml = workflow_yaml if workflow is not None else None
    ctx.code_artifact_metadata = code_artifact_metadata
    ctx.workflow_verification_evidence.code_artifact_metadata = code_artifact_metadata
    ctx.draft_declared_contract = contract_from_code_artifact_metadata(
        _earlier_file_promises(code_artifact_metadata, workflow_yaml)
    )
    ctx.runner_code_block_associations_by_label = associations
    ctx.last_full_workflow_test_ok = False
    # Credit and receipts were earned under the replaced candidate's settings, which block fingerprints omit.
    ctx.executed_block_fingerprints = {}
    _invalidate_test_evidence_on_edit(ctx, None, workflow.workflow_definition if workflow is not None else None)
    return outcome


def unseen_adoption(ctx: EmberContext) -> ProposalAdoptionOutcome | None:
    """An adoption the latest model response had not seen: its calls were written against the replaced draft."""
    if ctx.proposal_adoptions == ctx.proposal_adoptions_seen_by_model:
        return None
    return "adopted" if ctx.staged_workflow is not None else "cleared"


def _unseen_adoption_edit_refusal(ctx: EmberContext) -> dict[str, Any] | None:
    adoption = unseen_adoption(ctx)
    if adoption is None:
        return None
    LOG.info(
        "ember_candidate_publication_conflict",
        workflow_permanent_id=ctx.workflow_permanent_id,
        reason="token_changed",
        adoption=adoption,
    )
    return proposal_conflict_result(
        ctx, lost="This edit was not saved, so nothing was written.", reason="token_changed", adoption=adoption
    )


def proposal_conflict_result(
    ctx: EmberContext,
    *,
    lost: str,
    reason: EmberProposalConflictReason,
    adoption: ProposalAdoptionOutcome,
) -> dict[str, Any]:
    result: dict[str, Any] = {"ok": False, "conflict_reason": reason, "adoption": adoption}
    if reason == "run_bound":
        result["error"] = (
            f"{lost} Another test of this proposal had already started, and a proposal can be bound to only one "
            "test run. This turn's draft is unchanged."
        )
    elif adoption == "adopted":
        result["error"] = f"{lost} Another change replaced the pending proposal, and this turn now works on it."
        adopted_yaml = redact_raw_secrets_for_prompt(ctx.staged_workflow_yaml or "")
        adopted_yaml = drop_submitted_note_fields(adopted_yaml, keep_notes=ember_sees_notes(ctx))
        if len(adopted_yaml) > _BUILD_TEST_WORKFLOW_MAX_CHARS:
            result["adopted_workflow_yaml"] = adopted_yaml[: _BUILD_TEST_WORKFLOW_MAX_CHARS - 3] + "..."
            result["next_step"] = (
                "adopted_workflow_yaml is the workflow this turn now works on, "
                f"shortened at {_BUILD_TEST_WORKFLOW_MAX_CHARS} characters. "
                "Change it with edit_block, or test it as it is."
            )
        else:
            result["adopted_workflow_yaml"] = adopted_yaml
            result["next_step"] = (
                "adopted_workflow_yaml is the workflow this turn now works on. "
                "Apply your change to it, or test it as it is."
            )
    elif adoption in ("cleared", "canonical_fingerprint_mismatch"):
        result["error"] = (
            f"{lost} The pending proposal was removed or no longer matches the saved workflow, "
            "so this turn's draft was dropped."
        )
        result["next_step"] = "This turn now works from the saved workflow; read it again before editing."
    elif adoption == "kept":
        result["error"] = f"{lost} The proposal changed while this step was starting."
        result["next_step"] = "This turn's current draft is unchanged; edit or test it again."
    elif adoption == "claimed":
        result["error"] = f"{lost} The pending proposal is being accepted."
        result["next_step"] = "Wait for the accept to finish before editing or testing."
    elif adoption == "metadata_invalid":
        result["error"] = f"{lost} The pending proposal's record is unreadable, so this turn cannot replace it."
    else:
        result["error"] = f"{lost} The current proposal could not be read."
    return result


def _candidate_proposal_data(workflow: Workflow, workflow_yaml: str, ctx: EmberContext) -> dict[str, Any]:
    proposal = dict(workflow.model_dump(mode="json"))
    proposal[EMBER_PROPOSAL_YAML_KEY] = workflow_yaml
    carried_settings = (
        ctx.authored_private_workflow_settings
        if ctx.authored_private_workflow_settings is not None
        else ctx.private_workflow_settings
    )
    yaml_settings = private_workflow_settings_from_yaml(workflow_yaml)
    for name in ("extra_http_headers", "cdp_connect_headers"):
        headers = yaml_settings.get(name)
        carried_headers = carried_settings.get(name)
        if isinstance(headers, dict) and isinstance(carried_headers, dict):
            yaml_settings[name] = merge_masked_headers(headers, {**headers, **carried_headers})
    private_settings = submitted_private_workflow_settings(carried_settings, yaml_settings)
    strip_private_workflow_settings(proposal)
    proposal.pop("extra_http_headers", None)
    proposal.pop("cdp_connect_headers", None)
    proposal.pop("proxy_location", None)
    proposal.update(copy.deepcopy(private_settings))
    if private_settings:
        proposal[EMBER_PRIVATE_SETTINGS_KEY] = copy.deepcopy(private_settings)
    proposal[EMBER_PROPOSAL_UNVALIDATED_KEY] = True
    if ctx.code_artifact_metadata:
        proposal[EMBER_PROPOSAL_CODE_ARTIFACT_METADATA_KEY] = ctx.code_artifact_metadata
    return proposal


def with_file_promises(
    ctx: AgentContext,
    workflow_yaml: str,
    declarations: Mapping[str, Any],
    *,
    prior_yaml: str | None,
    prior_declared_contract: dict[str, object] | None,
) -> str:
    """An edit's text with the contract that the edit leaves. Its declarations only add to a contract that the edit
    writes itself. Otherwise they replace the promises of earlier declarations, or every promise if a step that the
    turn began with declares a file that the draft before did not promise, or is gone when another step does: an
    older promise can come from any of those steps."""
    saved: Workflow | None = None
    began_with: Mapping[str, Any] = {}
    if isinstance(ctx, EmberContext):
        saved = ctx.run_card_saved_workflow or ctx.saved_workflow
        began_with = _workflow_yaml_code_blocks_by_label(ctx.prior_ember_workflow_yaml or ctx.turn_start_workflow_yaml)
    before = effective_completion_contract(prior_yaml, saved)
    of_unknown_steps = declarations
    if began_with.keys() <= _workflow_yaml_code_blocks_by_label(workflow_yaml).keys():
        of_unknown_steps = {label: row for label, row in declarations.items() if label in began_with}
    stated = stated_promises(workflow_yaml)
    outdated = prior_declared_contract
    if stated is not None and stated != stated_promises(prior_yaml):
        outdated = None
    elif not _promised_files(of_unknown_steps).keys() <= promises_by_file(before).keys():
        outdated = before
    return reconcile_workflow_completion_contract(
        workflow_yaml,
        contract_from_code_artifact_metadata(declarations),
        previous_contract=outdated,
        prior_yaml=prior_yaml,
        saved=saved,
    )


def _file_promise_disclosure(ctx: EmberContext, prior_yaml: str | None, workflow_yaml: str) -> dict[str, Any]:
    """What an edit means for the agent's file promises: which ones are gone, and, if the promises or a code step
    changed, which ones stay although this turn did not declare them."""
    saved = ctx.run_card_saved_workflow or ctx.saved_workflow
    before, after = (
        promises_by_file(effective_completion_contract(text, saved)) for text in (prior_yaml, workflow_yaml)
    )
    blocks = _workflow_yaml_code_blocks_by_label(workflow_yaml)
    edited = {
        label
        for label, block in _workflow_yaml_code_blocks_by_label(prior_yaml).items()
        if _stated_value(block.get("code")) != _stated_value(blocks.get(label, {}).get("code"))
    }
    settled = _promised_files(
        {
            label: row
            for label, row in (ctx.code_artifact_metadata or {}).items()
            if label not in edited or _EARLIER_TURN_KEY not in row
        }
    )
    disclosure: dict[str, Any] = {}
    if (edited or before.keys() != after.keys()) and (
        kept := [asdict(promise) for file, promise in after.items() if file not in settled]
    ):
        disclosure["completion_contract_kept"] = kept
        disclosure["completion_contract_kept_message"] = (
            "Once this draft is saved, the workflow still promises the files in completion_contract_kept: a run "
            "that does not meet them ends as terminated. A test run checks them only if it runs the whole draft and "
            "the draft's own completion_contract names them. A completion_contract entry in the workflow_definition "
            "of a full workflow update replaces the earlier promises; null deletes them."
        )
    if dropped := [asdict(promise) for file, promise in before.items() if file not in after]:
        disclosure["completion_contract_dropped"] = dropped
        disclosure["completion_contract_dropped_message"] = (
            "This edit took the promises in completion_contract_dropped out of the workflow, so a run of the saved "
            "workflow no longer checks for them. A promise that is left can cover the same file under another id. If "
            "none does, a code_artifact_metadata row for the step that produces the file promises it again."
        )
    return disclosure


def client_visible_draft(workflow: Workflow, workflow_yaml: str, ctx: EmberContext) -> Workflow:
    """The draft for the editor, whose next save writes back every setting that the draft carries."""
    draft = Workflow.model_validate(_candidate_proposal_data(workflow, workflow_yaml, ctx))
    draft.workflow_definition.completion_contract = effective_completion_contract(
        workflow_yaml, ctx.run_card_saved_workflow or ctx.saved_workflow
    )
    return draft


class EmberCanonicalWorkflowUnavailableError(Exception):
    def __init__(self, workflow_permanent_id: str) -> None:
        super().__init__("No active workflow exists for the bound permanent ID")
        self.workflow_permanent_id = workflow_permanent_id


_UNAVAILABLE_AGENT_FACTS = (
    "Another save or test from this chat fails the same way. "
    "Agents are selected or created on the Agents page at /agents."
)
CANONICAL_WORKFLOW_UNAVAILABLE_ERROR = (
    "This chat's agent is unavailable: no active agent exists for its ID, so this change was not saved or tested. "
    + _UNAVAILABLE_AGENT_FACTS
)
CANONICAL_WORKFLOW_UNAVAILABLE_TEST_ERROR = (
    "This chat's agent is unavailable: no active agent exists for its ID, so this test was not started. "
    + _UNAVAILABLE_AGENT_FACTS
)


def record_canonical_workflow_unavailable(
    ctx: EmberContext,
    error: EmberCanonicalWorkflowUnavailableError,
    *,
    refused: Literal["publication", "test_start"],
) -> CanonicalWorkflowUnavailableFacts:
    facts: CanonicalWorkflowUnavailableFacts = {
        "workflow_permanent_id": error.workflow_permanent_id,
        "test_started": False,
        "detail": CANONICAL_WORKFLOW_UNAVAILABLE_TEST_ERROR,
    }
    # A test-start refusal says nothing about publication: a combined update-and-run may already have
    # published this call's candidate before the agent became unavailable.
    if refused == "publication":
        facts["candidate_published"] = False
        facts["detail"] = CANONICAL_WORKFLOW_UNAVAILABLE_ERROR
    ctx.canonical_workflow_unavailable = facts
    LOG.info("ember_canonical_workflow_unavailable", workflow_permanent_id=error.workflow_permanent_id, refused=refused)
    return facts


def canonical_workflow_unavailable_result(
    ctx: EmberContext,
    error: EmberCanonicalWorkflowUnavailableError,
    *,
    refused: Literal["publication", "test_start"],
) -> dict[str, Any]:
    facts = record_canonical_workflow_unavailable(ctx, error, refused=refused)
    return {"ok": False, "canonical_workflow_unavailable": dict(facts), "error": facts["detail"]}


async def require_active_canonical_workflow(ctx: EmberContext) -> Workflow:
    canonical = await app.DATABASE.workflows.get_workflow_by_permanent_id(
        workflow_permanent_id=ctx.workflow_permanent_id,
        organization_id=ctx.organization_id,
    )
    if canonical is None:
        raise EmberCanonicalWorkflowUnavailableError(ctx.workflow_permanent_id)
    return canonical


async def publish_workflow_candidate(
    ctx: EmberContext,
    *,
    workflow: Workflow,
    workflow_yaml: str,
    disposition: ProposalDisposition = "review_untested",
) -> str:
    """Durably publish admitted bytes before they become staged or visible.

    Returns the bytes that were stored. Accept reparses them without going back through
    ``_process_workflow_yaml``, so the title is resolved here — once, before the first durable
    write — and callers stage what was stored so every later equality check compares like with like.
    """
    if not ctx.workflow_copilot_chat_id:
        ctx.authored_private_workflow_settings = submitted_private_workflow_settings(
            ctx.authored_private_workflow_settings
            if ctx.authored_private_workflow_settings is not None
            else ctx.private_workflow_settings,
            private_workflow_settings_from_yaml(workflow_yaml),
        )
        ctx.private_workflow_settings = merge_private_workflow_settings(
            ctx.authored_private_workflow_settings,
            inherited_settings=inherited_header_settings(workflow),
        )
        return strip_ember_yaml_headers(workflow_yaml) or ""
    # Deletion takes this lock, so the active-row read and the candidate write cannot straddle a delete.
    async with app.DATABASE.workflows.acquire_workflow_creation_lock(ctx.workflow_permanent_id):
        canonical = await require_active_canonical_workflow(ctx)
        # The title this proposal froze was resolved when the turn parsed its YAML. Anything that renamed
        # the row since the turn opened -- background naming, or the user from the header -- has to win
        # here, or canonical_title would record that name while the bytes keep the stale one, and Accept
        # would read the two as agreeing and write the stale one back.
        # Anything that renamed the row since the turn opened -- background naming, or the user saving
        # from the header -- outranks the title this proposal froze when the turn parsed its YAML. The
        # baseline is the saved row at turn open: the submitted canvas can carry an unsaved rename that
        # differs from the row without anything having landed, and a blockless agent has no saved YAML.
        workflow.title = resolve_revision_title(
            workflow.title,
            canonical_title=canonical.title,
            opening_title=ctx.opening_workflow_title,
            canvas_rename=ctx.proposal_canvas_rename,
        )
        workflow_yaml = with_workflow_yaml_title(workflow_yaml, workflow.title)
        proposal = _candidate_proposal_data(workflow, workflow_yaml, ctx)
        workflow_yaml = strip_ember_yaml_headers(workflow_yaml) or ""
        proposal[EMBER_PROPOSAL_YAML_KEY] = workflow_yaml
        updated_chat = await app.DATABASE.workflow_params.publish_ember_candidate(
            organization_id=ctx.organization_id,
            workflow_copilot_chat_id=ctx.workflow_copilot_chat_id,
            proposal=proposal,
            owner_turn_id=ctx.turn_id,
            canonical_fingerprint=proposal_workflow_fingerprint(canonical),
            canonical_title=canonical.title,
            disposition=disposition,
            expected_owner_turn_id=ctx.proposal_owner_turn_id,
            expected_revision=ctx.proposal_revision,
        )
    metadata = ember_proposal_metadata(updated_chat.proposed_workflow)
    if metadata is None:
        raise RuntimeError("Candidate publication returned no ownership token")
    ctx.proposal_owner_turn_id = metadata.owner_turn_id
    ctx.proposal_revision = metadata.revision
    ctx.proposal_adopted = False
    ctx.proposal_canonical_fingerprint = metadata.canonical_fingerprint
    ctx.authored_private_workflow_settings = proposal.get(EMBER_PRIVATE_SETTINGS_KEY, {})
    ctx.private_workflow_settings = merge_private_workflow_settings(
        ctx.authored_private_workflow_settings,
        inherited_settings=inherited_header_settings(workflow),
    )
    ctx.proposal_workflow_run_id = metadata.workflow_run_id
    return workflow_yaml


async def _update_workflow(
    params: dict[str, Any],
    ctx: AgentContext,
    *,
    originating_call_id: str | None = None,
    block_scoped_authoring_prior_yaml: str | None = None,
) -> dict[str, Any]:
    def _blocked(block: AuthorTimeBlock) -> dict[str, Any]:
        _clear_code_authoring_repair_context(ctx)
        result: dict[str, Any] = {"ok": False, "error": block.error, "block_id": block.block_id}
        if block.user_facing_summary is not None:
            result["user_facing_summary"] = block.user_facing_summary
        if block.data:
            result["data"] = block.data
        return result

    def _tool_error(
        error: str, *, user_facing_summary: str | None = None, error_code: str | None = None
    ) -> dict[str, Any]:
        # The submission cannot become a Workflow, so there is no authored artifact to refuse:
        # report it honestly without a block identity, a turn halt, or a churn increment.
        result: dict[str, Any] = {"ok": False, "error": error}
        if user_facing_summary is not None:
            result["user_facing_summary"] = user_facing_summary
        if error_code is not None:
            result["error_code"] = error_code
        return result

    authority_error = _authority_tool_error(ctx, "update_workflow")
    if authority_error is not None:
        return _tool_error(authority_error)
    # Checked before the submission touches ctx; no await separates this from the metadata merge below.
    if isinstance(ctx, EmberContext) and (unseen_refusal := _unseen_adoption_edit_refusal(ctx)) is not None:
        return unseen_refusal

    workflow_yaml = params["workflow_yaml"]
    raw_conflict_marker_error = _raw_workflow_yaml_conflict_marker_error(workflow_yaml)
    if raw_conflict_marker_error is not None:
        return _tool_error(raw_conflict_marker_error, user_facing_summary=_compiled_authoring_user_summary())
    ctx.block_observation_refs = normalize_block_observation_refs(params.get("block_observation_refs"))
    ctx.raw_code_artifact_metadata = params.get("raw_code_artifact_metadata", params.get("code_artifact_metadata"))
    ctx.submitted_code_artifact_metadata_snapshot = copy.deepcopy(params.get("code_artifact_metadata"))
    params["workflow_yaml"] = workflow_yaml
    scout_trajectory = ctx.scout_trajectory
    normalization = _normalize_code_artifact_metadata_detailed(
        params.get("code_artifact_metadata"),
        workflow_yaml,
        scout_trajectory=scout_trajectory if isinstance(scout_trajectory, list) else None,
        verified_runtime_output_paths_by_label=_verified_runtime_output_contract_paths_by_label(ctx, workflow_yaml),
    )
    code_artifact_metadata = normalization.normalized
    schema_incompatibility_finding = merge_schema_incompatibilities(normalization.schema_incompatibilities)

    prior_workflow_yaml = ctx.workflow_yaml
    existing_metadata = ctx.code_artifact_metadata
    code_safety_errors = _code_block_safety_errors(workflow_yaml, prior_workflow_yaml)
    code_safety_rejection_facts: list[CodeSafetyRejectionFact] = []
    if code_safety_errors:
        _clear_code_authoring_repair_context(ctx)
        code_safety_rejection_facts = _code_safety_rejection_facts(
            code_safety_errors,
            submission_ref=originating_call_id,
        )
        rejected_labels = list(dict.fromkeys(fact.block_label for fact in code_safety_rejection_facts))
        _record_author_time_reject_outcome(
            ctx,
            reason_code="code_safety_reject",
            summary="Code authoring guardrail rejected the submitted code block.",
            structural_payload=_code_safety_reject_payload(code_safety_rejection_facts),
            block_labels=rejected_labels,
            code_safety_rejection_facts=code_safety_rejection_facts,
        )
    # Per-label salvage keeps conforming metadata across a rejection; a
    # rejected code block keeps nothing, since its yaml never becomes the
    # draft. Prior-draft labels survive every rejection gate below — the
    # accept path prunes to the submitted blocks once the draft switches.
    if code_artifact_metadata and not code_safety_errors:
        merged_metadata = {
            **(existing_metadata if isinstance(existing_metadata, dict) else {}),
            **code_artifact_metadata,
        }
        retained_labels = set(_workflow_yaml_code_blocks_by_label(workflow_yaml)) | set(
            _workflow_yaml_code_blocks_by_label(prior_workflow_yaml)
        )
        merged_metadata = {block: row for block, row in merged_metadata.items() if block in retained_labels}
        ctx.code_artifact_metadata = merged_metadata
        ctx.workflow_verification_evidence.code_artifact_metadata = merged_metadata
        _apply_code_artifact_requested_output_evidence_sources(ctx, merged_metadata)
        params["code_artifact_metadata"] = merged_metadata
    declarations = draft_declarations(ctx.code_artifact_metadata, workflow_yaml)
    human_facing_code_safety_errors = _human_facing_code_safety_errors(code_safety_errors)
    if human_facing_code_safety_errors:
        return _blocked(
            AuthorTimeBlock(
                block_id=CODE_SAFETY_BLOCK_ID,
                error="\n".join(human_facing_code_safety_errors),
                user_facing_summary=_code_seam_rejection_user_summary(
                    metadata_rejected=False,
                    code_rejected=True,
                ),
                data={
                    **_code_repair_progress_data(None),
                    "code_safety_rejection_facts": [
                        fact.model_dump(mode="json") for fact in code_safety_rejection_facts
                    ],
                },
            ),
        )
    vault_login_error = bitwarden_binding_change_error(workflow_yaml, ctx.request_policy)
    if vault_login_error is None:
        workflow_yaml, vault_login_error = await import_bound_vault_logins(workflow_yaml, ctx)
    if vault_login_error is not None:
        return _blocked(AuthorTimeBlock(block_id=CREDENTIAL_SCOUT_BLOCK_ID, error=vault_login_error))
    params["workflow_yaml"] = workflow_yaml
    credential_error = await _credential_reference_validation_error(workflow_yaml, ctx)
    if credential_error is not None:
        return _blocked(AuthorTimeBlock(block_id=CREDENTIAL_SCOUT_BLOCK_ID, error=credential_error))

    misbinding_findings = _credential_id_misbinding_findings(workflow_yaml)
    if misbinding_findings:
        LOG.info(
            "ember credential id misbinding finding",
            organization_id=ctx.organization_id,
            workflow_id=ctx.workflow_id,
            findings=misbinding_findings,
        )

    prior_yaml = _latest_draft_yaml(ctx)
    prior_declared_contract = ctx.draft_declared_contract

    # Runs on every emission path, not only when the LLM consults the schema, and validates only the
    # blocks this turn introduces or changes.
    authoring_validation = reject_authoring_violations(
        ctx,
        workflow_yaml,
        "_update_workflow",
        prior_workflow_yaml=block_scoped_authoring_prior_yaml,
    )
    if authoring_validation.reject is not None:
        return _blocked(authoring_validation.reject)
    workflow_yaml = authoring_validation.workflow_yaml

    try:
        workflow_yaml, connection_resolution = await canonicalize_named_connection_bindings(workflow_yaml, ctx)
        workflow_yaml, google_sheet_tab_resolution = await resolve_google_sheet_tabs_from_gid(workflow_yaml, ctx)
        # Ahead of the secret-field check: this copies stored Goal bytes into the candidate, so they are
        # judged like any other submitted text.
        goal_rewritten_labels = code_artifact_metadata_block_labels(ctx.submitted_code_artifact_metadata_snapshot)
        workflow_yaml = fill_missing_code_block_goals_in_yaml(
            workflow_yaml, code_artifact_metadata_declared_goals(ctx.submitted_code_artifact_metadata_snapshot)
        )
        goal_carry = carry_user_owned_goals_in_yaml(
            workflow_yaml,
            prior_yaml=prior_yaml,
            rebuilt_labels=goal_rewritten_labels | set(params.get("_rebuilt_block_labels") or ()),
            goal_rewritten_labels=goal_rewritten_labels,
        )
        workflow_yaml = goal_carry.workflow_yaml
        workflow_yaml = mark_page_waits_in_yaml(
            workflow_yaml, prior_yaml, ctx.persisted_workflow_yaml if isinstance(ctx, EmberContext) else None
        )
        workflow_yaml, kept_sensitivities = fill_input_sensitivities_in_yaml(workflow_yaml, ctx.input_sensitivities)
        # Copilot never writes images, and writes notes only with the Doc editor; saved values are carried.
        workflow_yaml = drop_submitted_note_fields(workflow_yaml, keep_notes=ember_sees_notes(ctx))
        workflow_yaml, kept_note_labels, dropped_note_labels = carry_block_notes_from_versions(
            workflow_yaml, prior_yaml, ctx.persisted_workflow_yaml if isinstance(ctx, EmberContext) else None
        )
        # After the goal and note carry, so copied text is judged like submitted text, and before binding, which
        # rewrites blocks the user did not touch.
        secret_locations = new_secret_field_locations(
            workflow_yaml,
            (ctx.persisted_workflow_yaml if isinstance(ctx, EmberContext) else None, prior_yaml),
            registered_secret_field_values(ctx),
        )
        if secret_locations:
            return _blocked(secret_field_refusal(ctx, secret_locations, path="tool"))
        # Here and not only in the conversion seam, so the row, the draft and apply_block_edit's anchor are one string;
        # binding only there left the saved block dying on the NameError the binder exists to prevent.
        workflow_yaml = bind_referenced_parameters_in_yaml(workflow_yaml)
        workflow_yaml = with_file_promises(
            ctx,
            workflow_yaml,
            declarations,
            prior_yaml=prior_yaml,
            prior_declared_contract=prior_declared_contract,
        )
        params["workflow_yaml"] = workflow_yaml
        submitted_definition = parse_workflow_yaml(workflow_yaml)
        prior_definition = parse_workflow_yaml(prior_yaml) if prior_yaml else None
        if isinstance(submitted_definition, dict) and isinstance(prior_definition, dict):
            inherited_settings = {
                key: prior_definition[key]
                for key in ("max_elapsed_time_minutes",)
                if key not in submitted_definition and key in prior_definition
            }
            if inherited_settings:
                submitted_definition.update(inherited_settings)
                workflow_yaml = dump_workflow_yaml(submitted_definition)
                params["workflow_yaml"] = workflow_yaml
        expected_exact_code_by_label = params.get("_expected_exact_code_by_label")
        if isinstance(expected_exact_code_by_label, dict):
            transformed_blocks_by_label = _workflow_yaml_code_blocks_by_label(workflow_yaml)
            changed_labels = [
                label
                for label, expected_source in expected_exact_code_by_label.items()
                if not isinstance(label, str)
                or not isinstance(expected_source, str)
                or transformed_blocks_by_label.get(label, {}).get("code") != expected_source
            ]
            if changed_labels:
                return _tool_error(
                    "The code that would be stored differs from the code that ran, so it was not saved or run. This "
                    "happens when the source holds a character the workflow file cannot keep exactly, such as a "
                    "U+0085 line break. Write that character as an escape inside the string and run the candidate "
                    "again.",
                    error_code="executed_source_changed_before_persistence",
                )
        prior_workflow = await _get_prior_workflow(ctx)
        workflow = await _process_workflow_yaml(
            workflow_id=ctx.workflow_id,
            workflow_permanent_id=ctx.workflow_permanent_id,
            organization_id=ctx.organization_id,
            workflow_yaml=workflow_yaml,
            settings_fallback_yaml=prior_yaml,
            settings_fallback_workflow=prior_workflow,
            private_workflow_settings=ctx.private_workflow_settings if isinstance(ctx, EmberContext) else None,
            prefer_live_title=isinstance(ctx, EmberContext) and ctx.agent_named_title is not None,
            for_offer=True,
        )
        webhook_callback_url = workflow.webhook_callback_url
        if (
            isinstance(submitted_definition, dict)
            and "webhook_callback_url" in submitted_definition
            and isinstance(webhook_callback_url, str)
            and webhook_callback_url != getattr(prior_workflow, "webhook_callback_url", None)
        ):
            workflow.webhook_callback_url = validate_webhook_url(
                webhook_callback_url, field_name="webhook_callback_url"
            )
        _record_workflow_proxy_location_span(workflow_yaml, workflow)

        # Runs materialize this proposal as their own version. The saved workflow
        # remains unchanged until Accept, including parameter and setting edits.
        if isinstance(ctx, EmberContext):
            # The durable write and the staged fields it backs move together, so a parallel tool
            # call cannot read a staged draft the store has not accepted.
            async with ctx.proposal_mutation_lock:
                # Publishing under an adopted token the model has not seen would overwrite that candidate.
                if (unseen_refusal := _unseen_adoption_edit_refusal(ctx)) is not None:
                    return unseen_refusal
                # A sibling write may have published since entry; the dropped/retyped facts
                # must name the draft this write replaces.
                prior_yaml = _latest_draft_yaml(ctx)
                try:
                    workflow_yaml = await publish_workflow_candidate(
                        ctx, workflow=workflow, workflow_yaml=workflow_yaml
                    )
                except EmberProposalConflictError as conflict:
                    stale_owner_turn_id, stale_revision = ctx.proposal_owner_turn_id, ctx.proposal_revision
                    adoption = await adopt_stored_workflow_candidate(ctx)
                    LOG.info(
                        "ember_candidate_publication_conflict",
                        workflow_permanent_id=ctx.workflow_permanent_id,
                        proposal_owner_turn_id=stale_owner_turn_id,
                        proposal_revision=stale_revision,
                        reason=conflict.reason,
                        adoption=adoption,
                        error=str(conflict),
                    )
                    return proposal_conflict_result(
                        ctx,
                        lost="This edit was not saved, so nothing was written.",
                        reason=conflict.reason,
                        adoption=adoption,
                    )
                except EmberCanonicalWorkflowUnavailableError as unavailable:
                    return canonical_workflow_unavailable_result(ctx, unavailable, refused="publication")
                ctx.staged_workflow_yaml = workflow_yaml
                ctx.staged_workflow = workflow
                ctx.has_staged_proposal = True
                ctx.workflow_yaml = workflow_yaml
                # Published under the lock so a waiting sibling reads this draft as its baseline;
                # the wrapper re-assigns the same pair after the tool returns.
                ctx.last_workflow = workflow
                ctx.last_workflow_yaml = workflow_yaml
        else:
            workflow_yaml = strip_ember_yaml_headers(workflow_yaml) or ""
            ctx.staged_workflow_yaml = workflow_yaml
            ctx.staged_workflow = workflow
            ctx.has_staged_proposal = True
            ctx.workflow_yaml = workflow_yaml
        ctx.draft_declared_contract = contract_from_code_artifact_metadata(declarations)
        ctx.input_sensitivities.update(named_input_sensitivities(submitted_definition))
        params["workflow_yaml"] = workflow_yaml
        if isinstance(ctx, EmberContext):
            # Recorded only once the draft is durably published, and before the next await, so a stop
            # during the draft announcement still sees the saved edit.
            record_edited_block_labels(ctx, prior_yaml, workflow_yaml)
            ctx.runner_code_block_associations_by_label = runner_code_block_associations(
                workflow_yaml,
                prior_associations=ctx.runner_code_block_associations_by_label,
                preserve_existing=params.get("_preserve_code_block_associations") is True,
            )
        _clear_code_authoring_repair_context(ctx)
        accepted_metadata = ctx.code_artifact_metadata
        if isinstance(accepted_metadata, dict) and accepted_metadata:
            pruned_metadata = draft_declarations(accepted_metadata, workflow_yaml)
            if pruned_metadata != accepted_metadata:
                ctx.code_artifact_metadata = pruned_metadata
                ctx.workflow_verification_evidence.code_artifact_metadata = pruned_metadata
        # Best-effort — narrative emit failures must never abort an
        # otherwise-successful update_workflow tool call. ``isinstance``
        # narrows the parameter's declared ``AgentContext`` to the
        # envelope-aware ``CopilotContext`` for mypy.
        changed_code_blocks = _changed_code_blocks(prior_workflow_yaml, workflow_yaml)
        dropped_prior_blocks, block_type_changes = _block_definition_changes(prior_yaml, workflow_yaml)
        file_promises = (
            _file_promise_disclosure(ctx, prior_yaml, workflow_yaml) if isinstance(ctx, EmberContext) else {}
        )
        # ponytail: re-normalizes the accepted text, repeating the drop log; thread the links out of
        # _process_workflow_yaml if the second parse matters. Best-effort: the workflow is already persisted.
        try:
            dropped_next_block_links = _normalize_ember_yaml_with_dropped_links(workflow_yaml)[1]
        except Exception as normalize_err:  # noqa: BLE001 - normalization can raise validation and constructor errors.
            LOG.warning("ember_dropped_next_block_links_failed", error=str(normalize_err))
            dropped_next_block_links = []
        written_diffs: list[CodeWriteDiff] = []
        if isinstance(ctx, EmberContext):
            # Best-effort — the workflow is already persisted, so a narrative detail must never
            # turn a successful write into a failed turn.
            try:
                # Keyed by the call that produced it, and extended rather than assigned: parallel
                # tool calls are the provider default, so a second write can land before the first
                # one's result drains, and one call can write more than one block.
                written_diffs, ctx.code_write_patch_budget = build_code_write_diffs(
                    _workflow_yaml_code_blocks_by_label(prior_workflow_yaml),
                    changed_code_blocks,
                    scrub=lambda text: scrub_secrets_from_text(ctx, text),
                    budget=ctx.code_write_patch_budget,
                )
                if written_diffs and originating_call_id is not None:
                    stashed = ctx.pending_code_write_diffs.get(originating_call_id, [])
                    ctx.pending_code_write_diffs[originating_call_id] = [*stashed, *written_diffs]
            except Exception as diff_err:
                LOG.warning("ember_code_write_diff_failed", error=str(diff_err))
        if isinstance(ctx, EmberContext) and ctx.stream is not None:
            try:
                await maybe_emit_design_end(ctx.stream, ctx)
                # The diffs ride the draft, which fires now, rather than the tool_result: a write
                # and its test share one tool call, so the result lands only after the run.
                await emit_workflow_draft(
                    ctx.stream,
                    ctx,
                    client_visible_draft(workflow, workflow_yaml, ctx),
                    code_diffs=written_diffs or None,
                    tool_call_id=originating_call_id,
                )
            except Exception as emit_err:
                LOG.warning("ember_narrative_workflow_draft_emit_failed", error=str(emit_err))
        disposition = persistence_disposition(ctx)
        disposition_message = _PERSISTENCE_MESSAGES[disposition]
        data: dict[str, Any] = {
            "persistence": disposition,
            "persistence_message": disposition_message,
            "message": disposition_message,
            "block_count": len(workflow.workflow_definition.blocks) if workflow.workflow_definition else 0,
        }
        stored_code, stored_code_withheld = _accepted_code_delta(changed_code_blocks)
        if stored_code:
            data["stored_code"] = stored_code
        if stored_code_withheld:
            data["stored_code_withheld"] = stored_code_withheld
        if dropped_prior_blocks:
            data["dropped_prior_blocks"] = dropped_prior_blocks
        if block_type_changes:
            data["block_type_changes"] = block_type_changes
        if dropped_next_block_links:
            data["dropped_next_block_links"] = dropped_next_block_links
        data.update(user_owned_goal_carry_disclosure(goal_carry))
        data.update(file_promises)
        notes_visible = ember_sees_notes(ctx)
        if kept_note_labels and notes_visible:
            data["stored_notes_kept"] = list(kept_note_labels)
            data["stored_notes_kept_message"] = (
                "The submitted YAML left out notes or descriptions on these blocks, so the values from the previous "
                "draft or the saved workflow were kept. "
                "A note or description sent as null or an empty string is deleted."
            )
            if isinstance(ctx, EmberContext):
                record_kept_note_texts(ctx, kept_note_labels, workflow_yaml)
        # Without the Doc editor the person never sees notes, so a lost one is not mentioned at all.
        if dropped_note_labels and notes_visible:
            data["stored_notes_dropped"] = dropped_note_labels
            data["stored_notes_dropped_message"] = (
                "These blocks had notes but were removed or changed type in the accepted workflow, so their notes are gone: "
                + ", ".join(dropped_note_labels)
                + ". stored_notes_dropped_text has what they said."
            )
            data["stored_notes_dropped_text"] = stored_notes_for_labels(
                dropped_note_labels,
                prior_yaml,
                ctx.persisted_workflow_yaml if isinstance(ctx, EmberContext) else None,
            )
        marked_inputs = {
            key: level for key, level in kept_sensitivities.items() if level != WorkflowParameterSensitivity.PERMISSIVE
        }
        if marked_inputs:
            data["stored_sensitivity_kept"] = marked_inputs
            data["stored_sensitivity_kept_message"] = (
                "The submitted YAML left out the sensitivity of these inputs, so each keeps the one it had. "
                "An input with sensitivity: permissive is a normal one."
            )
        if stored_code or stored_code_withheld:
            LOG.info(
                "ember write returned stored code",
                returned_chars={label: len(code) for label, code in stored_code.items()},
                withheld_labels=stored_code_withheld,
            )
        # Best-effort — the workflow is already persisted by this point, so an advisory that trips on
        # crafted block code must never turn a successful update into a failed turn.
        try:
            advisory_labels = _advisory_labels_by_diagnostic(changed_code_blocks, workflow_yaml)
        except Exception as advisory_err:
            LOG.warning("ember_advisory_code_block_diagnostics_failed", error=str(advisory_err))
            advisory_labels = {}
        try:
            scanner_labels = await _scanner_advisory_labels_by_message(changed_code_blocks, ctx.organization_id)
        except Exception as scanner_err:
            LOG.warning("ember_scanner_advisory_diagnostics_failed", error=str(scanner_err))
            scanner_labels = {}
        findings = _author_time_findings(
            schema_incompatibility=schema_incompatibility_finding,
            metadata_violations=normalization.violations,
            code_block_diagnostics=advisory_labels,
            scanner_diagnostics=scanner_labels,
        )
        findings = [*findings, *authoring_validation.findings]
        if findings:
            data["findings"] = findings
        if authoring_validation.legacy_engine_blocks:
            data["legacy_engine_blocks"] = list(authoring_validation.legacy_engine_blocks)
        if connection_resolution:
            data["connection_resolution"] = connection_resolution
        if google_sheet_tab_resolution:
            data["google_sheet_tab_resolution"] = google_sheet_tab_resolution
        return {
            "ok": True,
            "data": data,
            "_workflow": workflow,
        }
    except (yaml.YAMLError, ValidationError, SkyvernHTTPException, BaseWorkflowHTTPException) as e:
        return _tool_error(
            f"{INTERNAL_VALIDATION_FAILURE_PREFIX}{scrub_secrets_from_text(ctx, str(e))}",
            user_facing_summary="This change can't be saved yet, so I'm fixing it before I offer it.",
        )


def _record_workflow_proxy_location_span(workflow_yaml: str, workflow: Workflow) -> None:
    input_present, input_proxy_location = _raw_yaml_proxy_location(workflow_yaml)
    effective_proxy_location = _proxy_location_trace_value(runtime_proxy_location(workflow.proxy_location))
    with ember_span(
        "workflow_proxy_location_normalized",
        data={
            "input_proxy_location_present": input_present,
            "input_proxy_location": input_proxy_location,
            "effective_proxy_location": effective_proxy_location,
        },
    ):
        pass


def _record_workflow_update_result(
    ember_ctx: Any, result: dict[str, Any], prior_definition: WorkflowDefinition | None = None
) -> None:
    if not (result.get("ok") and "_workflow" in result):
        return

    wf: Workflow = result["_workflow"]
    ember_ctx.last_workflow = wf
    ember_ctx.last_workflow_yaml = ember_ctx.workflow_yaml or None
    ember_ctx.effective_workflow_proxy_location = runtime_proxy_location(wf.proxy_location)
    data = result.get("data")
    if isinstance(data, dict):
        block_count = data.get("block_count")
        if isinstance(block_count, int):
            ember_ctx.last_update_block_count = block_count
    ember_ctx.update_workflow_called = True
    _invalidate_test_evidence_on_edit(ember_ctx, prior_definition, wf.workflow_definition)


def _invalidate_test_evidence_on_edit(
    ember_ctx: EmberContext, prior_definition: WorkflowDefinition | None, new_definition: WorkflowDefinition | None
) -> None:
    ember_ctx.test_after_update_done = False
    ember_ctx.last_test_ok = None
    clear_active_run_evidence_on_workflow_edit(ember_ctx)
    # A fresh workflow edit invalidates the prior test's failure state —
    # otherwise an exhausted POST_UPDATE_NUDGE on the new draft would raise
    # CopilotNonRetriableNavError with the old run's error, telling the user
    # to "verify the URL" for a URL they just corrected in the new draft.
    ember_ctx.last_test_non_retriable_nav_error = None
    _invalidate_verified_state_on_edit(ember_ctx, prior_definition, new_definition)

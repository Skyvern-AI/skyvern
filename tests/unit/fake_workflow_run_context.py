"""Shared minimal duck type for ``WorkflowRunContext`` in unit tests.

Used by branch-criteria / Jinja evaluation tests and while-loop integration tests
that call ``Block.format_block_parameter_template_from_workflow_run_context`` without
booting a full workflow runtime.
"""

from __future__ import annotations

from typing import Any

from skyvern.forge.sdk.workflow.context_manager import BlockOutcome, TrueCondition, WorkflowRunContext


class FakeWorkflowRunContext:
    def __init__(
        self,
        *,
        values: dict[str, Any],
        secrets: dict[str, Any] | None = None,
        include_secrets_in_templates: bool = False,
        block_metadata: dict[str, dict[str, Any]] | None = None,
        workflow_run_outputs: dict[str, Any] | None = None,
    ) -> None:
        self.values = dict(values)
        self.secrets = secrets or {}
        self.login_identifier_secret_ids: set[str] = set()
        self.username_secret_ids: set[str] = set()
        self.inherited_secret_input_placeholders: frozenset[str] = frozenset()
        self._platform_smtp_secret_ids: dict[str, str] = {}
        self.include_secrets_in_templates = include_secrets_in_templates
        self.blocks_metadata: dict[str, dict[str, Any]] = {
            label: dict(meta) for label, meta in (block_metadata or {}).items()
        }

        self.workflow_title = "wf-title"
        self.workflow_id = "wf-id"
        self.workflow_permanent_id = "wf-perm-id"
        self.workflow_run_id = "wf-run-id"
        self.organization_id: str | None = None
        self.browser_session_id: str | None = None
        self.workflow_run_outputs: dict[str, Any] = dict(workflow_run_outputs or {})
        self.block_outcomes: dict[str, BlockOutcome] = {}
        self.true_condition: TrueCondition | None = None
        self.carried_block_labels: set[str] = set()
        self.succeeded_code_block_labels: set[str] = set()
        self.parameters: dict[str, Any] = {}
        self._powerbi_hop_tokens: dict[str, str] = {}
        self._powerbi_hop_refusals: dict[str, str] = {}
        self.workflow = None

    def get_powerbi_hop_token(self, block_label: str) -> str | None:
        return self._powerbi_hop_tokens.get(block_label)

    def get_powerbi_hop_refusal(self, block_label: str) -> str | None:
        return self._powerbi_hop_refusals.get(block_label)

    def get_block_metadata(self, label: str | None) -> dict[str, Any]:
        if not label:
            return {}
        return dict(self.blocks_metadata.get(label, {}))

    def update_block_metadata(self, label: str, metadata: dict[str, Any]) -> None:
        if label in self.blocks_metadata:
            self.blocks_metadata[label].update(metadata)
        else:
            self.blocks_metadata[label] = dict(metadata)

    def resolve_effective_workflow_system_prompt(self) -> str | None:
        return None

    def record_block_workflow_system_prompt(self, label: str, value: str | None) -> None:
        return None

    def resolve_block_notes_section(self, label: str) -> str | None:
        return None

    def has_value(self, key: str) -> bool:
        return key in self.values

    def set_value(self, key: str, value: Any) -> None:
        self.values[key] = value

    async def cancel_failure_evidence_capture(self) -> None:
        return None

    def build_workflow_run_summary(self) -> dict[str, Any]:
        return {}

    def get_original_secret_value_or_none(self, secret_id_or_value: Any) -> Any:
        if isinstance(secret_id_or_value, str) and secret_id_or_value in self.secrets:
            return self.secrets[secret_id_or_value]
        return None

    # Borrow the real implementations so scoping and outcome behavior cannot drift from production.
    credential_template_entries = WorkflowRunContext.credential_template_entries
    platform_smtp_parameter_keys = WorkflowRunContext.platform_smtp_parameter_keys
    platform_smtp_placeholders = WorkflowRunContext.platform_smtp_placeholders
    agent_unmasked_platform_secret_ids = WorkflowRunContext.agent_unmasked_platform_secret_ids
    reject_platform_smtp_template_references = WorkflowRunContext.reject_platform_smtp_template_references
    record_block_outcome = WorkflowRunContext.record_block_outcome
    get_block_outcome = WorkflowRunContext.get_block_outcome
    mask_secrets_in_data = WorkflowRunContext.mask_secrets_in_data
    mask_secrets_in_output = WorkflowRunContext.mask_secrets_in_output
    secrets_hidden_in_output = WorkflowRunContext.secrets_hidden_in_output
    with_secret_inputs = WorkflowRunContext.with_secret_inputs

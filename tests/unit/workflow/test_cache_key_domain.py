"""Tests for automatic domain-based cache key enrichment."""

from datetime import datetime, timezone

from skyvern.forge.sdk.workflow.models.block import BlockType, TaskBlock
from skyvern.forge.sdk.workflow.models.parameter import (
    OutputParameter,
    ParameterType,
    WorkflowParameter,
    WorkflowParameterType,
)
from skyvern.forge.sdk.workflow.models.workflow import Workflow, WorkflowDefinition
from skyvern.services.workflow_script_service import (
    _extract_first_block_domain,
    resolve_target_domain_for_run_provenance,
)


def _output_param(key: str = "out") -> OutputParameter:
    return OutputParameter(
        parameter_type=ParameterType.OUTPUT,
        key=key,
        description="",
        output_parameter_id="op_test",
        workflow_id="w_test",
        created_at=datetime.now(timezone.utc),
        modified_at=datetime.now(timezone.utc),
    )


def _task_block(label: str, url: str | None = None) -> TaskBlock:
    return TaskBlock(
        label=label,
        block_type=BlockType.TASK,
        output_parameter=_output_param(f"{label}_out"),
        url=url,
        title="Test",
        navigation_goal="Do something",
    )


def _workflow_param(key: str) -> WorkflowParameter:
    now = datetime.now(timezone.utc)
    return WorkflowParameter(
        workflow_parameter_id=f"wp_{key}",
        workflow_parameter_type=WorkflowParameterType.STRING,
        workflow_id="w_test",
        key=key,
        created_at=now,
        modified_at=now,
    )


def _workflow(blocks: list, cache_key: str = "default") -> Workflow:
    return Workflow(
        workflow_id="w_test",
        organization_id="o_test",
        title="Test Workflow",
        workflow_permanent_id="wpid_test",
        version=1,
        is_saved_task=False,
        workflow_definition=WorkflowDefinition(blocks=blocks, parameters=[]),
        cache_key=cache_key,
        created_at=datetime.now(timezone.utc),
        modified_at=datetime.now(timezone.utc),
    )


class TestExtractFirstBlockDomain:
    def test_extracts_domain_from_first_block_with_url(self) -> None:
        blocks = [_task_block("step1", url="https://www.fanr.gov.ae/documents")]
        wf = _workflow(blocks)
        assert _extract_first_block_domain(wf, {}) == "www.fanr.gov.ae"

    def test_skips_blocks_without_url(self) -> None:
        blocks = [
            _task_block("step1", url=None),
            _task_block("step2", url="https://search.gov.hk/results"),
        ]
        wf = _workflow(blocks)
        assert _extract_first_block_domain(wf, {}) == "search.gov.hk"

    def test_renders_jinja_template_url(self) -> None:
        blocks = [_task_block("step1", url="{{ target_url }}")]
        wf = _workflow(blocks)
        params = {"target_url": "https://www.irs.gov/apply-ein"}
        assert _extract_first_block_domain(wf, params) == "www.irs.gov"

    def test_resolves_parameter_key_reference(self) -> None:
        """url field holding a bare parameter key resolves via the parameters dict.

        Mirrors BaseTaskBlock.execute() which replaces self.url with the parameter
        value when self.url matches a parameter key. Without this resolution the
        cache key at run start renders to the literal parameter name (e.g.
        ``default:website_url:v2``) and never matches any persisted script, while
        mid-run gen — after block execution mutates self.url — renders the real
        domain. Scripts get persisted under the correct key but are never loaded
        at run start.
        """
        blocks = [_task_block("step1", url="website_url")]
        wf = _workflow(blocks)
        params = {"website_url": "https://secure.example.com/login"}
        assert _extract_first_block_domain(wf, params) == "secure.example.com"

    def test_parameter_key_reference_takes_precedence_over_jinja(self) -> None:
        """When url is a bare key that matches a parameter, use the parameter value,
        not Jinja rendering of the literal string."""
        blocks = [_task_block("step1", url="target_site")]
        wf = _workflow(blocks)
        params = {"target_site": "https://portal.example.org/dashboard"}
        # Without the fix this would return "target_site" (literal jinja render).
        assert _extract_first_block_domain(wf, params) == "portal.example.org"


class TestResolveTargetDomainForRunProvenance:
    def test_omits_unresolved_url_parameter_key(self) -> None:
        wf = _workflow(
            [
                _task_block("step1", url="website_url"),
                _task_block("step2", url="https://later.example.com"),
            ]
        )
        wf.workflow_definition.parameters = [_workflow_param("website_url")]

        assert resolve_target_domain_for_run_provenance(wf, {}) == ""
        assert resolve_target_domain_for_run_provenance(wf, {"website_url": ""}) == ""

    def test_sanitizes_resolved_domain(self) -> None:
        wf = _workflow([_task_block("step1", url="website_url")])
        wf.workflow_definition.parameters = [_workflow_param("website_url")]

        assert (
            resolve_target_domain_for_run_provenance(
                wf,
                {"website_url": "https://user:secret@Jobs.Example.com/openings"},
            )
            == "jobs.example.com"
        )

    def test_omits_bare_url_literal_that_is_not_a_declared_parameter(self) -> None:
        """A misconfigured ``url`` that is a bare identifier (neither a declared
        parameter nor a runtime value) resolves to a single-label host; provenance
        must omit it rather than record the literal as a fake domain."""
        wf = _workflow([_task_block("step1", url="unknown_key")])

        assert resolve_target_domain_for_run_provenance(wf, {}) == ""

"""Regression tests for workflow-definition conversion."""

import pytest

from skyvern.forge.sdk.workflow.exceptions import WorkflowDefinitionHasUndefinedParameters
from skyvern.forge.sdk.workflow.models.block import CodeBlock
from skyvern.forge.sdk.workflow.models.web_search_block import WebSearchBlock
from skyvern.forge.sdk.workflow.workflow_definition_converter import convert_workflow_definition
from skyvern.schemas.workflows import (
    CodeBlockYAML,
    ForLoopBlockYAML,
    TaskBlockYAML,
    WebSearchBlockYAML,
    WorkflowDefinitionYAML,
)


@pytest.mark.parametrize(("key", "named"), [("items", "'items'"), ("gone_output", "'gone'")])
def test_undefined_for_loop_parameter_is_a_422_validation_error(key: str, named: str) -> None:
    definition = WorkflowDefinitionYAML(
        parameters=[],
        blocks=[
            ForLoopBlockYAML(
                label="loop_items",
                loop_over_parameter_key=key,
                loop_blocks=[TaskBlockYAML(label="process_item", url="https://example.com")],
            )
        ],
    )

    with pytest.raises(WorkflowDefinitionHasUndefinedParameters) as exc_info:
        convert_workflow_definition(definition, workflow_id="wf_test")

    assert exc_info.value.status_code == 422
    assert "loop_items" in exc_info.value.message
    assert f"'{key}'" in exc_info.value.message
    assert named in exc_info.value.message


def test_web_search_outcome_codes_survive_conversion() -> None:
    definition = WorkflowDefinitionYAML(
        parameters=[],
        blocks=[
            WebSearchBlockYAML(
                label="search",
                query="documents",
                no_results_error_code="NO_SEARCH_RESULTS",
                no_match_error_code="NO_MATCHING_RESULT",
                prompt="Filter the results.",
            )
        ],
    )
    converted = convert_workflow_definition(definition, workflow_id="wf_test")
    block = converted.blocks[0]
    assert isinstance(block, WebSearchBlock)
    assert block.no_results_error_code == "NO_SEARCH_RESULTS"
    assert block.no_match_error_code == "NO_MATCHING_RESULT"


@pytest.mark.parametrize(
    "data_schema",
    [None, {"type": "object", "properties": {"total": {"type": "string"}}}],
)
def test_code_block_data_schema_survives_conversion(data_schema: dict[str, object] | None) -> None:
    definition = WorkflowDefinitionYAML(
        parameters=[],
        blocks=[
            CodeBlockYAML(
                label="lookup",
                code="return {'total': '1'}",
                prompt="Read the total",
                data_schema=data_schema,
            )
        ],
    )

    converted = convert_workflow_definition(definition, workflow_id="wf_test")
    block = converted.blocks[0]

    assert isinstance(block, CodeBlock)
    assert block.data_schema == data_schema

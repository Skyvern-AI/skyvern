"""Tests for workflow parameter key and block label validation.

These tests ensure that parameter keys and block labels are valid Python/Jinja2 identifiers,
preventing runtime errors like "'State_' is undefined" when using keys like "State_/_Province".
"""

from collections.abc import Callable
from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from skyvern.constants import SCRUBBED_VALUE
from skyvern.exceptions import InvalidWorkflowParameter
from skyvern.forge.sdk.workflow.models.parameter import WorkflowParameter, WorkflowParameterType
from skyvern.forge.sdk.workflow.service import WorkflowService
from skyvern.schemas.workflows import (
    TaskBlockYAML,
    WorkflowCreateYAMLRequest,
    WorkflowParameterYAML,
    sanitize_block_label,
    sanitize_parameter_key,
    sanitize_workflow_yaml_with_references,
)
from skyvern.utils.templating import replace_jinja_reference


class TestIdentifierValidation:
    """Tests for parameter key and block label validation."""

    @pytest.mark.parametrize(
        ("model_name", "value"),
        [
            pytest.param("parameter", "my_parameter", id="parameter-key"),
            pytest.param("parameter", "param123", id="parameter-key-with-numbers"),
            pytest.param("parameter", "_private_param", id="parameter-key-underscore-prefix"),
            pytest.param("parameter", "x", id="parameter-key-single-letter"),
            pytest.param("parameter", "résumé", id="canonical-unicode-key"),
            pytest.param("parameter", "ﬁle", id="noncanonical-unicode-key"),
            pytest.param("block", "東京", id="canonical-unicode-label"),
            pytest.param("block", "ｐage", id="noncanonical-unicode-label"),
            pytest.param("block", "my_task", id="block-label"),
            pytest.param("block", "task123", id="block-label-with-numbers"),
            pytest.param("block", "_private_task", id="block-label-underscore-prefix"),
        ],
    )
    def test_valid_keys(self, model_name: str, value: str) -> None:
        if model_name == "parameter":
            param = WorkflowParameterYAML(
                key=value,
                workflow_parameter_type=WorkflowParameterType.STRING,
            )
            assert param.key == value
        else:
            block = TaskBlockYAML(label=value, url="https://example.com")
            assert block.label == value

    @pytest.mark.parametrize(
        ("model_name", "value", "error_fragment"),
        [
            pytest.param("parameter", "State_/_Province", "not a valid parameter name", id="parameter-invalid-char"),
            pytest.param("parameter", "state-or-province", "not a valid parameter name", id="parameter-hyphen"),
            pytest.param("parameter", "some.property", "not a valid parameter name", id="parameter-dot"),
            pytest.param("parameter", "123param", "not a valid parameter name", id="parameter-digit-prefix"),
            pytest.param("parameter", "my parameter", "whitespace", id="parameter-whitespace"),
            pytest.param("parameter", "my\tparameter", "whitespace", id="parameter-tab"),
            pytest.param("parameter", "param*value", "not a valid parameter name", id="parameter-asterisk"),
            pytest.param("block", "task/block", "not a valid label", id="block-invalid-char"),
            pytest.param("block", "task-block", "not a valid label", id="block-hyphen"),
            pytest.param("block", "123task", "not a valid label", id="block-digit-prefix"),
            pytest.param("block", "", "empty", id="block-empty"),
            pytest.param("block", "   ", "empty", id="block-whitespace-only"),
            pytest.param("block", "my task", "not a valid label", id="block-space"),
        ],
    )
    def test_invalid_keys(self, model_name: str, value: str, error_fragment: str) -> None:
        with pytest.raises(ValidationError) as exc_info:
            if model_name == "parameter":
                WorkflowParameterYAML(
                    key=value,
                    workflow_parameter_type=WorkflowParameterType.STRING,
                )
            else:
                TaskBlockYAML(label=value, url="https://example.com")

        assert error_fragment in str(exc_info.value).lower()


class TestSanitizers:
    """Tests for identifier sanitizers."""

    @pytest.mark.parametrize(
        ("sanitizer", "raw_value", "expected"),
        [
            pytest.param(sanitize_block_label, "State/Province", "State_Province", id="block-label-slash"),
            pytest.param(sanitize_block_label, "my-block", "my_block", id="block-label-hyphen"),
            pytest.param(sanitize_block_label, "block.name", "block_name", id="block-label-dot"),
            pytest.param(sanitize_block_label, "State_/_Province", "State_Province", id="block-label-mixed-specials"),
            pytest.param(sanitize_block_label, "a__b___c", "a_b_c", id="block-label-collapse-underscores"),
            pytest.param(sanitize_block_label, "_my_block_", "my_block", id="block-label-trim-underscores"),
            pytest.param(sanitize_block_label, "123abc", "_123abc", id="block-label-digit-prefix"),
            pytest.param(sanitize_block_label, "_123abc", "_123abc", id="block-label-digit-prefix-after-strip"),
            pytest.param(sanitize_block_label, "///", "block", id="block-label-default"),
            pytest.param(sanitize_block_label, "", "block", id="block-label-empty-default"),
            pytest.param(sanitize_block_label, "my_valid_label", "my_valid_label", id="block-label-valid-unchanged"),
            pytest.param(sanitize_block_label, "my block name", "my_block_name", id="block-label-spaces"),
            pytest.param(sanitize_parameter_key, "State/Province", "State_Province", id="parameter-key-slash"),
            pytest.param(sanitize_parameter_key, "my-param", "my_param", id="parameter-key-hyphen"),
            pytest.param(sanitize_parameter_key, "param.name", "param_name", id="parameter-key-dot"),
            pytest.param(sanitize_parameter_key, "///", "parameter", id="parameter-key-default"),
            pytest.param(sanitize_parameter_key, "", "parameter", id="parameter-key-empty-default"),
            pytest.param(sanitize_parameter_key, "my_valid_key", "my_valid_key", id="parameter-key-valid-unchanged"),
        ],
    )
    def test_sanitizers(self, sanitizer: Callable[[str], str], raw_value: str, expected: str) -> None:
        assert sanitizer(raw_value) == expected


class TestReplaceJinjaReference:
    """Tests for the replace_jinja_reference function."""

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            pytest.param("Value is {{ old_key }}", "Value is {{ new_key }}", id="simple-reference"),
            pytest.param("Value is {{old_key}}", "Value is {{new_key}}", id="no-space-reference"),
            pytest.param("Value is {{ old_key.field }}", "Value is {{ new_key.field }}", id="attribute-access"),
            pytest.param(
                "Value is {{ old_key | default('') }}",
                "Value is {{ new_key | default('') }}",
                id="filter-expression",
            ),
            pytest.param("Value is {{ old_key[0] }}", "Value is {{ new_key[0] }}", id="index-access"),
            pytest.param(
                "{{ old_key }} and {{ old_key.field }}",
                "{{ new_key }} and {{ new_key.field }}",
                id="multiple-occurrences",
            ),
            pytest.param("{{ old_key_extended }}", "{{ old_key_extended }}", id="partial-match-unchanged"),
            pytest.param("{{ other_key }}", "{{ other_key }}", id="different-key-unchanged"),
            pytest.param(
                "{{ current_index < old_key }}",
                "{{ current_index < new_key }}",
                id="mid-expression-reference",
            ),
            pytest.param(
                "{% if old_key %}go{% endif %}",
                "{% if new_key %}go{% endif %}",
                id="statement-block-reference",
            ),
            pytest.param(
                "{% for item in old_key %}{{ item }}{% endfor %}",
                "{% for item in new_key %}{{ item }}{% endfor %}",
                id="for-statement-reference",
            ),
            pytest.param(
                "{{ old_key | default('old_key') }}",
                "{{ new_key | default('old_key') }}",
                id="quoted-literal-unchanged",
            ),
            pytest.param(
                "{% if other_old_key %}go{% endif %}",
                "{% if other_old_key %}go{% endif %}",
                id="statement-partial-match-unchanged",
            ),
        ],
    )
    def test_replace_jinja_reference(self, text: str, expected: str) -> None:
        assert replace_jinja_reference(text, "old_key", "new_key") == expected


class TestSanitizeWorkflowYamlWithReferences:
    """Tests for the sanitize_workflow_yaml_with_references function."""

    @pytest.mark.parametrize(
        ("label", "target", "nested"),
        [("extract_data", "extract_data_2", False), ("Ext Data", "Ext_Data_2", False), ("x", "x_2", True)],
    )
    def test_duplicate_labels_keep_shared_route_reference_resolution(
        self, label: str, target: str, nested: bool
    ) -> None:
        producer = {"label": label, "block_type": "code", "code": "value = 1"}
        repeated = (
            {"label": "each", "block_type": "for_loop", "loop_over_parameter_key": "items", "loop_blocks": [producer]}
            if nested
            else producer
        )
        reference = "{{ " + label + "_output }}"
        definition = {
            "parameters": [
                {"parameter_type": "workflow", "key": "items", "workflow_parameter_type": "json"},
                {"parameter_type": "context", "key": "value", "source_parameter_key": label + "_output"},
            ],
            "blocks": [producer, repeated, {"label": "consume", "block_type": "code", "code": reference}],
            "workflow_system_prompt": reference,
            "error_code_mapping": {"example": reference},
            **({"finally_block_label": label} if not nested else {}),
        }

        result = sanitize_workflow_yaml_with_references({"title": "Example", "workflow_definition": definition})

        sanitized = result["workflow_definition"]
        expected = "{{ " + target + "_output }}"
        assert sanitized["blocks"][-1]["code"] == expected
        assert sanitized["parameters"][1]["source_parameter_key"] == target + "_output"
        assert sanitized["workflow_system_prompt"] == expected
        assert sanitized["error_code_mapping"]["example"] == expected
        if not nested:
            assert sanitized["finally_block_label"] == target
        WorkflowCreateYAMLRequest.model_validate(result)

    def test_sanitize_updates_next_block_label(self) -> None:
        """Test that next_block_label is updated when label is sanitized."""
        workflow_yaml = {
            "title": "Test Workflow",
            "workflow_definition": {
                "parameters": [],
                "blocks": [
                    {"label": "block-1", "block_type": "task", "next_block_label": "block-2"},
                    {"label": "block-2", "block_type": "task"},
                ],
            },
        }
        result = sanitize_workflow_yaml_with_references(workflow_yaml)
        assert result["workflow_definition"]["blocks"][0]["label"] == "block_1"
        assert result["workflow_definition"]["blocks"][0]["next_block_label"] == "block_2"
        assert result["workflow_definition"]["blocks"][1]["label"] == "block_2"

    def test_sanitize_no_changes_needed(self) -> None:
        """Test that valid labels are unchanged."""
        workflow_yaml = {
            "title": "Test Workflow",
            "workflow_definition": {"parameters": [], "blocks": [{"label": "valid_label", "block_type": "task"}]},
        }
        result = sanitize_workflow_yaml_with_references(workflow_yaml)
        assert result["workflow_definition"]["blocks"][0]["label"] == "valid_label"

    def test_sanitize_empty_workflow_definition(self) -> None:
        """Test handling of missing workflow_definition."""
        workflow_yaml = {"title": "Test Workflow"}
        result = sanitize_workflow_yaml_with_references(workflow_yaml)
        assert result == workflow_yaml

    def test_sanitize_block_label_collision(self) -> None:
        """Test that block labels that sanitize to the same value get unique suffixes."""
        workflow_yaml = {
            "title": "Test Workflow",
            "workflow_definition": {
                "parameters": [],
                "blocks": [
                    {"label": "state/province", "block_type": "task"},
                    {"label": "state-province", "block_type": "task"},
                ],
            },
        }
        result = sanitize_workflow_yaml_with_references(workflow_yaml)
        labels = [b["label"] for b in result["workflow_definition"]["blocks"]]
        assert labels[0] == "state_province"
        assert labels[1] == "state_province_2"
        # Ensure they are unique
        assert len(set(labels)) == len(labels)

    def test_sanitize_parameter_key_collision(self) -> None:
        """Test that parameter keys that sanitize to the same value get unique suffixes."""
        workflow_yaml = {
            "title": "Test Workflow",
            "workflow_definition": {
                "parameters": [
                    {"key": "user/input", "parameter_type": "workflow"},
                    {"key": "user-input", "parameter_type": "workflow"},
                ],
                "blocks": [
                    {
                        "label": "my_task",
                        "block_type": "task",
                        "navigation_goal": "Use {{ user/input }} and {{ user-input }}",
                    }
                ],
            },
        }
        result = sanitize_workflow_yaml_with_references(workflow_yaml)
        keys = [p["key"] for p in result["workflow_definition"]["parameters"]]
        assert keys[0] == "user_input"
        assert keys[1] == "user_input_2"
        # Ensure references are updated correctly
        nav_goal = result["workflow_definition"]["blocks"][0]["navigation_goal"]
        assert "{{ user_input }}" in nav_goal
        assert "{{ user_input_2 }}" in nav_goal

    def test_sanitize_collision_with_existing_valid_label(self) -> None:
        """Test that sanitized labels don't collide with already-valid labels."""
        workflow_yaml = {
            "title": "Test Workflow",
            "workflow_definition": {
                "parameters": [],
                "blocks": [
                    {"label": "my_block", "block_type": "task"},
                    {"label": "my-block", "block_type": "task"},
                ],
            },
        }
        result = sanitize_workflow_yaml_with_references(workflow_yaml)
        labels = [b["label"] for b in result["workflow_definition"]["blocks"]]
        assert labels[0] == "my_block"
        assert labels[1] == "my_block_2"

    def test_sanitize_label_shorthand_does_not_corrupt_output_ref(self) -> None:
        """Ensure shorthand label replacement does not corrupt _output references.

        When a label like 'block-1' is sanitized to 'block_1', both the shorthand
        {{ block-1 }} and output {{ block-1_output }} patterns must be updated
        independently without the shorthand replacement corrupting the _output form.
        """
        workflow_yaml = {
            "title": "Test Workflow",
            "workflow_definition": {
                "parameters": [],
                "blocks": [
                    {
                        "label": "block-1",
                        "block_type": "task",
                        "navigation_goal": "{{ block-1 }} and {{ block-1_output }}",
                    }
                ],
            },
        }
        result = sanitize_workflow_yaml_with_references(workflow_yaml)
        goal = result["workflow_definition"]["blocks"][0]["navigation_goal"]
        assert "{{ block_1 }}" in goal
        assert "{{ block_1_output }}" in goal


@pytest.mark.parametrize(
    ("parameter_type", "value"),
    [
        (WorkflowParameterType.INTEGER, "3.9"),
        (WorkflowParameterType.INTEGER, "true"),
        (WorkflowParameterType.FLOAT, "true"),
        (WorkflowParameterType.INTEGER, SCRUBBED_VALUE),
    ],
)
def test_run_input_of_the_wrong_shape_is_rejected_at_submit(parameter_type: WorkflowParameterType, value: str) -> None:
    now = datetime.now(timezone.utc)
    parameter = WorkflowParameter(
        workflow_parameter_id="wp_count",
        workflow_parameter_type=parameter_type,
        key="count",
        workflow_id="w_1",
        created_at=now,
        modified_at=now,
    )
    with pytest.raises(InvalidWorkflowParameter):
        WorkflowService._serialize_workflow_run_parameter_value(parameter, value)

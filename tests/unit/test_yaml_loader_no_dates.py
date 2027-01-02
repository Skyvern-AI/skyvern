"""Regression tests for SKY-8799.

PyYAML's default ``SafeLoader`` resolves ISO 8601 strings into Python
``datetime`` objects. When users embed such strings inside the
``default_value`` of a JSON workflow parameter, those values become
``datetime`` instances on the way in and then crash ``json.dumps`` on
the way back out, producing::

    TypeError: Object of type datetime is not JSON serializable

``skyvern.utils.yaml_loader.safe_load_no_dates`` removes the timestamp
implicit resolver so the values stay as plain strings.
"""

import pytest
import yaml
from yaml.nodes import Node

from skyvern.forge.sdk.routes.ember import _process_workflow_yaml
from skyvern.forge.sdk.workflow.definition_limits import MAX_WORKFLOW_DEFINITION_YAML_BYTES
from skyvern.utils.yaml_loader import (
    NoDatesSafeLoader,
    compose_no_dates,
    dump_escaped_yaml,
    dump_workflow_yaml,
    format_yaml_error,
    safe_load_no_dates,
    safe_load_workflow_definition_no_dates,
)

pytestmark = pytest.mark.usefixtures("no_saved_workflow")


def _marks(node: Node) -> list[tuple[int, int, int]]:
    marks = [(mark.index, mark.line, mark.column) for mark in (node.start_mark, node.end_mark)]
    if isinstance(node.value, list):
        for item in node.value:
            for child in item if isinstance(item, tuple) else (item,):
                marks += _marks(child)
    return marks


def test_safe_load_no_dates_preserves_other_implicit_types() -> None:
    parsed = safe_load_no_dates(
        """
        an_int: 42
        a_float: 3.14
        a_bool: true
        a_null: null
        a_list: [1, 2, 3]
        """
    )
    assert parsed["an_int"] == 42
    assert parsed["a_float"] == 3.14
    assert parsed["a_bool"] is True
    assert parsed["a_null"] is None
    assert parsed["a_list"] == [1, 2, 3]
    assert safe_load_no_dates("a: !") == {"a": None}

    repeated = "block: {keys: [a]}\nshared: &shared [1]\nalias: *shared"
    for load in (safe_load_no_dates, safe_load_workflow_definition_no_dates):
        first = load(repeated)
        assert first["alias"] is first["shared"]
        first["block"]["keys"].append("b")
        first["shared"].append(2)
        assert load(repeated) == {"block": {"keys": ["a"]}, "shared": [1], "alias": [1]}

        # Python 3.11 can parse this chain but not pickle it.
        chain = ["last: &a0 [1]"] + [f"last: &a{index} [*a{index - 1}]" for index in range(1, 600)]
        value, depth = load("\n".join(chain))["last"], 0
        while value != 1:
            (value,), depth = value, depth + 1
        assert depth == 600

    escaped = {
        "goals": [("x" * pad + " a \U0001f600long\u00e9 line\ud800 ") * 12 for pad in range(40)],
        "code": ["it's\nquoted\n" * 8, "a \nb", "a\n b"],
    }
    assert dump_escaped_yaml(escaped) == yaml.safe_dump(escaped, sort_keys=False)

    # libyaml puts each of these keys on another line than PyYAML does.
    for key in ("k" * 125, "\u8cea" * 60, "a\rb", ""):
        schema = {"properties": {key: {"type": "string"}}}
        assert dump_workflow_yaml(schema) == yaml.safe_dump(schema, sort_keys=False, allow_unicode=True, width=1 << 30)

    assert safe_load_workflow_definition_no_dates("seed: &seed [1]\nvalue: [*seed, *seed]")["value"] == [[1], [1]]
    assert safe_load_workflow_definition_no_dates("seed: &seed {value: 1}\nmerged: {<<: *seed}")["merged"]["value"] == 1
    assert len(safe_load_no_dates("value: " + ("x" * 100_000))["value"]) == 100_000

    assert len(safe_load_workflow_definition_no_dates("value: " + ("x" * 180_000))["value"]) == 180_000

    with pytest.raises(yaml.YAMLError, match=f"{MAX_WORKFLOW_DEFINITION_YAML_BYTES} bytes"):
        safe_load_workflow_definition_no_dates("value: " + ("x" * MAX_WORKFLOW_DEFINITION_YAML_BYTES))

    # Refused while parsing: the loader never reaches the unclosed mapping at the end.
    with pytest.raises(yaml.YAMLError, match="graph visits"):
        safe_load_workflow_definition_no_dates("value: [" + ("a, " * 20_000) + "{")

    assert safe_load_workflow_definition_no_dates("value: 1:30:30")["value"] == 5430
    with pytest.raises(yaml.YAMLError, match="numbers of at most"):
        safe_load_workflow_definition_no_dates("value: 1" + (":30" * 400))
    with pytest.raises(yaml.YAMLError, match="characters of text"):
        safe_load_workflow_definition_no_dates(
            "seed: &seed " + ("x" * 300_000) + "\nvalue: [" + ("*seed, " * 9) + "*seed]"
        )

    aliases = ["seed: &seed [1]"]
    previous = "seed"
    for index in range(14):
        current = f"level_{index}"
        aliases.append(f"{current}: &{current} [*{previous}, *{previous}]")
        previous = current
    with pytest.raises(yaml.YAMLError, match="10000 graph visits"):
        safe_load_workflow_definition_no_dates("\n".join(aliases))

    merges = ["seed: &seed {value: 1}"]
    previous = "seed"
    for index in range(14):
        current = f"merge_{index}"
        merges.append(f"{current}: &{current} {{<<: [*{previous}, *{previous}]}}")
        previous = current
    with pytest.raises(yaml.YAMLError, match="10000 graph visits"):
        safe_load_workflow_definition_no_dates("\n".join(merges))

    cyclic = "value: &value [*value]"
    with pytest.raises(yaml.YAMLError, match="recursive YAML alias"):
        safe_load_workflow_definition_no_dates(cyclic)

    deeply_nested = "value: " + "[" * 500 + "0" + "]" * 500
    with pytest.raises(yaml.YAMLError, match="nesting is too deep"):
        safe_load_workflow_definition_no_dates(deeply_nested)


@pytest.mark.asyncio
async def test_process_workflow_yaml_keeps_json_parameter_iso_strings() -> None:
    workflow = await _process_workflow_yaml(
        workflow_id="wf-123",
        settings_fallback_yaml="enable_self_healing: false",
        workflow_permanent_id="wfp-123",
        organization_id="org-123",
        workflow_yaml="""
title: Test
workflow_definition:
  parameters:
    - parameter_type: workflow
      key: payload
      workflow_parameter_type: json
      default_value:
        id: "12345"
        metadata:
          created_at: 2023-10-27T10:00:00Z
          updated_at: 2023-10-28T14:30:00Z
  blocks:
    - block_type: navigation
      label: step1
      url: https://example.com
      title: Step 1
      navigation_goal: Open the page
""",
    )

    parameter = workflow.get_parameter("payload")
    assert parameter is not None
    assert parameter.default_value is not None

    metadata = parameter.default_value["metadata"]
    assert metadata["created_at"] == "2023-10-27T10:00:00Z"
    assert metadata["updated_at"] == "2023-10-28T14:30:00Z"
    assert isinstance(metadata["created_at"], str)
    assert isinstance(metadata["updated_at"], str)


def test_format_yaml_error_pins_line_and_column_for_marked_errors() -> None:
    # Misaligned indent under "- label: first" — PyYAML reports the
    # block-collection failure at line 4 col 4 (1-indexed), with the
    # parent collection context at line 3 col 3.
    bad_yaml = "title: Test\nblocks:\n  - label: first\n   bad_indent: oops\n"

    with pytest.raises(yaml.YAMLError) as excinfo:
        safe_load_no_dates(bad_yaml)

    detail = format_yaml_error(excinfo.value)
    assert detail == (
        "Invalid YAML: expected <block end>, but found '<block mapping start>' "
        "at line 4, column 4 "
        "(while parsing a block collection at line 3, column 3)"
    )

    # libyaml puts the end of the first two at another place.
    for text in ("a: 1", "[a: ]\n", "a: |\n  \U0001f600 b\nc: d\n"):
        node = compose_no_dates(text)
        assert node is not None
        assert _marks(node) == _marks(NoDatesSafeLoader(text).get_single_node())

    # libyaml words the first error differently and accepts the other four.
    for rejected in (bad_yaml, "a: |#c", "a: [b?, c]", "a: \tb", "%YAML 1.1# c\n---\na: "):
        with pytest.raises(yaml.YAMLError) as expected:
            yaml.load(rejected, Loader=yaml.SafeLoader)
        with pytest.raises(yaml.YAMLError) as actual:
            safe_load_no_dates(rejected)
        assert str(actual.value) == str(expected.value)


def test_format_yaml_error_falls_back_for_plain_yaml_errors() -> None:
    detail = format_yaml_error(yaml.YAMLError("something generic"))
    assert detail == "Invalid YAML: something generic"


def test_format_yaml_error_handles_blank_message() -> None:
    detail = format_yaml_error(yaml.YAMLError(""))
    assert detail == "Invalid YAML"

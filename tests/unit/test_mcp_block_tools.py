"""Tests for MCP block tools (skyvern_block_schema, skyvern_block_validate)."""

from __future__ import annotations

import copy
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import get_args
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastmcp import Client
from playwright.async_api import Page

from skyvern.cli.mcp_tools import blocks, mcp
from skyvern.cli.mcp_tools.blocks import (
    AGENT_STEP_KNOWLEDGE_TOPIC,
    CODE_BLOCK_RUNTIME_TOPIC,
    NOTES_KNOWLEDGE_TOPIC,
    _parse_knowledge_topics,
    skyvern_block_schema,
    skyvern_block_validate,
    skyvern_workflow_knowledge,
)
from skyvern.config import settings
from skyvern.forge import app
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.core.skyvern_context import SkyvernContext
from skyvern.forge.sdk.workflow.context_manager import WorkflowRunContext
from skyvern.forge.sdk.workflow.exceptions import (
    FailedToFormatJinjaStyleParameter,
    InvalidWaitBlockTime,
    MissingJinjaVariables,
    WorkflowDefinitionValidationException,
)
from skyvern.forge.sdk.workflow.models.block import CodeBlock, TaskBlock
from skyvern.forge.sdk.workflow.models.code_block_recorder import (
    _LOCATOR_ACTION_MAP,
    _LOCATOR_FACTORY_METHODS,
    _PAGE_ACTION_MAP,
)
from skyvern.forge.sdk.workflow.models.parameter import OutputParameter, ParameterType
from skyvern.forge.sdk.workflow.workflow_definition_converter import convert_workflow_definition
from skyvern.schemas.workflows import (
    AGENT_STEP_BLOCK_SUMMARY,
    AGENT_STEP_LLM_FLAG,
    BLOCK_TYPE_MAP,
    BLOCK_YAML_SUBCLASSES,
    BlockType,
    WorkflowDefinitionYAML,
)


@pytest.mark.asyncio
async def test_workflow_knowledge_hides_doc_editor_topic_from_public_mcp() -> None:
    result = await skyvern_workflow_knowledge(topics=[NOTES_KNOWLEDGE_TOPIC])

    assert result["ok"] is False
    assert NOTES_KNOWLEDGE_TOPIC not in result["error"]["hint"]


@pytest.mark.asyncio
async def test_workflow_knowledge_renders_the_code_block_runtime_names_from_the_executor() -> None:
    result = await skyvern_workflow_knowledge(topics=[CODE_BLOCK_RUNTIME_TOPIC])

    assert result["ok"] is True
    content = result["data"]["sections"][CODE_BLOCK_RUNTIME_TOPIC]["content"]
    safe_vars = CodeBlock.build_safe_vars()
    for name in ("zip", "ValueError", "sorted"):
        assert name in safe_vars["__builtins__"]
        assert name in content
    assert "open" not in safe_vars["__builtins__"]
    assert "- datetime: UTC, date, datetime, timedelta, timezone" in content
    assert "- html: escape" in content
    assert "{{current_date}}" in content
    assert "solve_captcha" in content

    def segments(prefix: str) -> list[set[str]]:
        line = next((line for line in content.splitlines() if line.startswith(prefix)), None)
        assert line is not None, f"no line starts with {prefix!r}"
        return [set(re.findall(r"[\w.]+", segment.split(":", 1)[1])) for segment in line.split(";")]

    page_calls, page_or_locator, locator_only = segments("Recorded as timeline actions")
    assert {f"page.{name}" for name in _PAGE_ACTION_MAP} | {"page.keyboard.press"} <= page_calls
    for name in _LOCATOR_ACTION_MAP:
        assert [name in page_or_locator, name in locator_only].count(True) == 1
    assert all(hasattr(Page, name) for name in page_or_locator)
    assert {"set_input_files", "drag_to", "press_sequentially"} <= locator_only
    assert "inner_text" not in {*_PAGE_ACTION_MAP, *_LOCATOR_ACTION_MAP}
    assert not any("inner_text" in segment for segment in (page_calls, page_or_locator, locator_only))
    assert "inner_text" in content

    factories_on_page, factories_on_locator = segments("Locator factories")
    for name in {"locator", *_LOCATOR_FACTORY_METHODS}:
        assert [name in factories_on_page, name in factories_on_locator].count(True) == 1
    assert all(hasattr(Page, name) for name in factories_on_page)
    assert "evaluate(js, arg=None)" in content


@pytest.mark.asyncio
async def test_workflow_knowledge_reports_a_missing_document_as_an_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from skyvern.cli.mcp_tools import blocks

    monkeypatch.setattr(blocks, "_KB_PATH", tmp_path / "missing.txt")
    monkeypatch.setattr(blocks, "_knowledge_topic_cache", None)

    result = await blocks.skyvern_workflow_knowledge()

    assert result["ok"] is False
    assert result["error"]["code"] == "SDK_ERROR"


@pytest.mark.asyncio
async def test_block_schema_hides_internal_note_fields() -> None:
    result = await skyvern_block_schema(block_type="navigation")

    properties = result["data"]["schema"]["properties"]
    assert "navigation_goal" in properties
    assert not {"notes", "trailing_notes", "description"} & properties.keys()


def _wait_block(wait_sec: int | None) -> dict[str, str | int]:
    block: dict[str, str | int] = {"block_type": "wait", "label": "let_page_settle"}
    return block if wait_sec is None else {**block, "wait_sec": wait_sec}


@pytest.mark.asyncio
@pytest.mark.parametrize("max_sec", [settings.WORKFLOW_WAIT_BLOCK_MAX_SEC, 5])
async def test_wait_schema_range_matches_validate_and_converter(monkeypatch: pytest.MonkeyPatch, max_sec: int) -> None:
    """Catches the wait schema advertising a wait_sec range (e.g. default 0) that workflow saves reject."""
    monkeypatch.setattr(settings, "WORKFLOW_WAIT_BLOCK_MAX_SEC", max_sec)
    wait = (await skyvern_block_schema(block_type="wait"))["data"]
    examples_before = copy.deepcopy(blocks.BLOCK_EXAMPLES)
    for_loop = (await skyvern_block_schema(block_type="for_loop"))["data"]["schema"]

    for node in (wait["schema"], for_loop["$defs"]["WaitBlockYAML"]):
        prop = node["properties"]["wait_sec"]
        assert prop["type"] == "integer"
        assert "default" not in prop
        assert node["required"].count("wait_sec") == 1
        assert (prop["minimum"], prop["maximum"]) == (1, max_sec)
    lo = wait["schema"]["properties"]["wait_sec"]["minimum"]
    hi = wait["schema"]["properties"]["wait_sec"]["maximum"]
    assert lo <= wait["example"]["wait_sec"] <= hi
    assert blocks.BLOCK_EXAMPLES == examples_before

    for wait_sec in (lo, hi):
        block = _wait_block(wait_sec)
        assert (await skyvern_block_validate(block_json=json.dumps(block)))["ok"] is True
        convert_workflow_definition(WorkflowDefinitionYAML(parameters=[], blocks=[block]), workflow_id="wf_test")

    nested = {"block_type": "for_loop", "label": "each_plan", "loop_blocks": [_wait_block(0)]}
    rejected = [(_wait_block(v), v) for v in (lo - 1, -1, hi + 1)] + [(_wait_block(None), 0), (nested, 0)]
    for bad_block, wait_sec in rejected:
        validation = await skyvern_block_validate(block_json=json.dumps(bad_block))
        with pytest.raises(InvalidWaitBlockTime) as excinfo:
            convert_workflow_definition(
                WorkflowDefinitionYAML(parameters=[], blocks=[bad_block]), workflow_id="wf_test"
            )

        exc = excinfo.value
        assert isinstance(exc, WorkflowDefinitionValidationException)
        assert exc.status_code == 422
        assert "let_page_settle" in exc.message
        assert f"wait time {wait_sec}" in exc.message
        assert f"between 1 and {hi}" in exc.message
        assert validation["ok"] is False
        assert validation["error"]["message"] == exc.message


@pytest.mark.parametrize(
    ("hidden_block", "message"),
    [
        (
            {
                "block_type": "powerbi_query",
                "label": "read_powerbi",
                "connection_id": "moc_owner",
                "dataset_id": "{{ dataset_id }}",
                "query": "{{ dax_query }}",
            },
            "Power BI queries are not currently available.",
        ),
    ],
    ids=["unavailable-powerbi"],
)
@pytest.mark.asyncio
async def test_hidden_block_types_are_left_out_of_schema_and_nested_validation(
    monkeypatch: pytest.MonkeyPatch, hidden_block: dict[str, str], message: str
) -> None:
    monkeypatch.setattr(blocks, "_powerbi_queries_available", lambda: False)

    listed = await skyvern_block_schema()
    specific = await skyvern_block_schema(block_type=hidden_block["block_type"])
    nested = await skyvern_block_validate(
        block_json=json.dumps(
            {
                "block_type": "for_loop",
                "label": "outer_loop",
                "loop_over_parameter_key": "rows",
                "loop_blocks": [hidden_block],
            }
        )
    )

    assert hidden_block["block_type"] not in listed["data"]["block_types"]
    assert specific["ok"] is False and message in specific["error"]["message"]
    assert nested["ok"] is False and message in nested["error"]["message"]


_AGENT_STEP_BLOCK = {"block_type": "agent_step", "label": "decide", "prompt": "Pick the cheapest plan"}
_LOOPED_AGENT_STEP_BLOCK = {
    "block_type": "for_loop",
    "label": "each_plan",
    "loop_over_parameter_key": "plans",
    "loop_blocks": [_AGENT_STEP_BLOCK],
}


def test_block_summaries_cover_every_block_yaml_class() -> None:
    union_types = {model.model_fields["block_type"].default.value for model in get_args(BLOCK_YAML_SUBCLASSES)}

    assert set(blocks.BLOCK_SUMMARIES) == union_types - {BlockType.TASK.value, BlockType.TaskV2.value}
    assert BlockType.TASK.value in BLOCK_TYPE_MAP


@pytest.mark.parametrize("enabled", [True, False])
@pytest.mark.asyncio
async def test_agent_step_is_described_and_validated_only_for_a_flagged_request_org(
    monkeypatch: pytest.MonkeyPatch, enabled: bool
) -> None:
    hook = AsyncMock(return_value=enabled)
    monkeypatch.setattr(app.AGENT_FUNCTION, "agent_step_enabled", hook)
    monkeypatch.setattr(app.AGENT_FUNCTION, "get_mcp_request_organization_id", lambda: "o_request")

    with skyvern_context.scoped(SkyvernContext()):
        listing = await skyvern_block_schema()
        lookup = await skyvern_block_schema(block_type="agent_step")
        unknown = await skyvern_block_schema(block_type="no_such_block")
        knowledge = await skyvern_workflow_knowledge()
        topic = await skyvern_workflow_knowledge(topics=[AGENT_STEP_KNOWLEDGE_TOPIC])
        validations = [
            await skyvern_block_validate(block_json=json.dumps(block))
            for block in (_AGENT_STEP_BLOCK, _LOOPED_AGENT_STEP_BLOCK)
        ]

    hook.assert_awaited_with("o_request")
    assert ("agent_step" in listing["data"]["block_types"]) is enabled
    assert ("agent_step" in unknown["error"]["hint"]) is enabled
    assert lookup["ok"] is enabled
    assert (AGENT_STEP_KNOWLEDGE_TOPIC in knowledge["data"]["topics"]) is enabled
    assert topic["ok"] is enabled
    for result in validations:
        assert result["ok"] is enabled
    if enabled:
        assert listing["data"]["block_types"]["agent_step"] == AGENT_STEP_BLOCK_SUMMARY
        assert lookup["data"]["summary"] == AGENT_STEP_BLOCK_SUMMARY
        assert {"prompt", "data_schema", "tools", "max_turns", "parameter_keys"} <= set(
            lookup["data"]["schema"]["properties"]
        )
        assert AGENT_STEP_BLOCK_SUMMARY in topic["data"]["sections"][AGENT_STEP_KNOWLEDGE_TOPIC]["content"]
    else:
        assert "agent_step" not in lookup["error"]["hint"]
        for refusal in (lookup, *validations):
            assert AGENT_STEP_LLM_FLAG in refusal["error"]["message"]


@pytest.mark.asyncio
async def test_in_process_client_validates_agent_step_for_the_skyvern_context_org(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hook = AsyncMock(return_value=True)
    monkeypatch.setattr(app.AGENT_FUNCTION, "agent_step_enabled", hook)

    with skyvern_context.scoped(SkyvernContext(organization_id="o_copilot")):
        async with Client(mcp) as client:
            result = await client.call_tool(
                "skyvern_block_validate", {"block_json": json.dumps(_LOOPED_AGENT_STEP_BLOCK)}
            )

    assert result.data["ok"] is True, result.data
    hook.assert_awaited_with("o_copilot")


@pytest.mark.parametrize("unresolvable", ["no_org", "no_forge_app"])
@pytest.mark.asyncio
async def test_agent_step_is_left_to_the_server_when_the_org_cannot_be_checked(
    monkeypatch: pytest.MonkeyPatch, unresolvable: str
) -> None:
    if unresolvable == "no_org":
        monkeypatch.setattr(app.AGENT_FUNCTION, "get_mcp_request_organization_id", lambda: None)
    else:
        monkeypatch.setitem(app.__dict__, "_inst", None)

    with skyvern_context.scoped(SkyvernContext()):
        listing = await skyvern_block_schema()
        validation = await skyvern_block_validate(block_json=json.dumps(_LOOPED_AGENT_STEP_BLOCK))

    assert listing["data"]["block_types"]["agent_step"] == AGENT_STEP_BLOCK_SUMMARY
    assert validation["ok"] is True


CONNECTED_ACCOUNT_MARKER = "x-skyvern-connected-account"
CONNECTED_ACCOUNT_FIELDS = {
    ("file_upload", "google_credential_id"),
    ("file_download", "google_credential_id"),
    ("send_email", "credential_id"),
    ("send_email", "connection_id"),
    ("google_sheets_read", "credential_id"),
    ("email_inbox", "connection_id"),
    ("email_inbox", "credential_id"),
    ("google_sheets_write", "credential_id"),
    ("powerbi_query", "connection_id"),
    ("integration_action", "connection_id"),
}


@pytest.mark.asyncio
async def test_block_schema_marker_alone_finds_exactly_the_connected_account_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(blocks, "_powerbi_queries_available", lambda: True)

    listed = await skyvern_block_schema()
    marked: set[tuple[str, str]] = set()
    for block_type in listed["data"]["block_types"]:
        result = await skyvern_block_schema(block_type=block_type)
        assert result["ok"] is True, result
        schema = result["data"]["schema"]
        if "$ref" in schema:
            # Recursive loop blocks publish their own root as a $ref; other blocks nested in $defs are not walked.
            schema = schema["$defs"][schema["$ref"].removeprefix("#/$defs/")]
        for field, prop in schema["properties"].items():
            if prop.get(CONNECTED_ACCOUNT_MARKER) is True:
                marked.add((block_type, field))

    assert marked == CONNECTED_ACCOUNT_FIELDS


_JINJA_EXPRESSION = re.compile(r"\{\{.*?\}\}")

_BROWSER_TASK_OUTPUT = {"status": "completed", "extracted_information": {"abstract": "a study abstract"}}
_NON_TASK_OUTPUT = {"summary": "a short summary"}
# A direct (non-website) download records file fields with no extracted_information, so no .output alias.
_DIRECT_FILE_DOWNLOAD_OUTPUT = {
    "file_name": "report.pdf",
    "downloaded_files": [{"url": "https://files.example.test/report.pdf", "filename": "report.pdf"}],
    "downloaded_file_urls": ["https://files.example.test/report.pdf"],
}
_HTTP_REQUEST_OUTPUT = {
    "status_code": 200,
    "headers": {"Content-Type": "application/json"},
    "body": {"metric": "30 %"},
    "response_body": {"metric": "30 %"},
}
_TEMPLATING_FAMILY_OUTPUTS = {
    "label": _BROWSER_TASK_OUTPUT,
    "extract_items": _BROWSER_TASK_OUTPUT,
    "get_data": _BROWSER_TASK_OUTPUT,
    "summarize_notes": _NON_TASK_OUTPUT,
    "fetch_report": _DIRECT_FILE_DOWNLOAD_OUTPUT,
    "fetch_metric": _HTTP_REQUEST_OUTPUT,
}


def _templating_context() -> WorkflowRunContext:
    ctx = WorkflowRunContext(
        workflow_title="t",
        workflow_id="w_kb",
        workflow_permanent_id="wpid_kb",
        workflow_run_id="wr_kb",
        aws_client=MagicMock(),
    )
    for label, value in _TEMPLATING_FAMILY_OUTPUTS.items():
        ctx.register_block_reference_variable(label, value)
    return ctx


def _refuted_expressions(line: str) -> set[str]:
    """The section refutes a shape either as "X raises ..." or as "Y (NOT X)"."""
    if "raises" in line:
        return set(_JINJA_EXPRESSION.findall(line.split("raises", 1)[0]))
    if "NOT" in line:
        return set(_JINJA_EXPRESSION.findall(line.split("NOT", 1)[1]))
    return set()


def _documented_block_output_expressions() -> tuple[set[str], set[str]]:
    section = _parse_knowledge_topics()["parameter_templating"]["content"]
    taught: set[str] = set()
    refuted: set[str] = set()
    for line in section.splitlines():
        line_refuted = _refuted_expressions(line)
        for expression in _JINJA_EXPRESSION.findall(line):
            if "<" in expression:
                continue
            root = expression.strip("{} ").split(".")[0].split("|")[0].strip()
            if root not in _TEMPLATING_FAMILY_OUTPUTS:
                continue
            (refuted if expression in line_refuted else taught).add(expression)
    return taught - refuted, refuted


def _kb_block() -> TaskBlock:
    return TaskBlock(
        label="downstream",
        title="t",
        output_parameter=OutputParameter(
            parameter_type=ParameterType.OUTPUT,
            key="downstream_output",
            output_parameter_id="op_kb",
            workflow_id="w_kb",
            created_at=datetime.now(UTC),
            modified_at=datetime.now(UTC),
        ),
    )


def test_parameter_templating_block_output_examples_match_the_real_registrar() -> None:
    taught, refuted = _documented_block_output_expressions()
    taught_roots = {expression.strip("{} ").split(".")[0].split("|")[0].strip() for expression in taught}
    assert taught_roots == set(_TEMPLATING_FAMILY_OUTPUTS)
    assert len(taught) >= len(_TEMPLATING_FAMILY_OUTPUTS) + 2
    assert refuted

    ctx = _templating_context()
    block = _kb_block()

    for expression in sorted(taught):
        assert block.format_block_parameter_template_from_workflow_run_context(expression, ctx), expression

    for expression in sorted(refuted):
        with pytest.raises((FailedToFormatJinjaStyleParameter, MissingJinjaVariables)):
            block.format_block_parameter_template_from_workflow_run_context(expression, ctx)


def test_parameter_templating_block_output_examples_resolve_to_the_documented_values() -> None:
    ctx = _templating_context()
    block = _kb_block()

    def render(expression: str) -> str:
        return block.format_block_parameter_template_from_workflow_run_context(expression, ctx)

    assert render("{{ label.output }}") == render("{{ label.extracted_information }}")
    assert "a study abstract" in render("{{ label.output }}")
    assert "extracted_information" in render("{{ label }}")
    assert render("{{ summarize_notes.summary }}") == "a short summary"

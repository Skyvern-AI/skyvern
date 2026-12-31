"""Unit tests for WorkflowTriggerBlock template rendering and depth checking."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from skyvern.forge.agent_functions import AgentFunction
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.core.skyvern_context import SkyvernContext
from skyvern.forge.sdk.experimentation import providers as providers_module
from skyvern.forge.sdk.workflow.context_manager import WorkflowContextManager, WorkflowRunContext
from skyvern.forge.sdk.workflow.exceptions import (
    InvalidWorkflowDefinition,
    PayloadTemplateRenderError,
    PayloadTemplateSyntaxError,
)
from skyvern.forge.sdk.workflow.models.block import (
    _JSON_TYPE_MARKER,
    FailedToFormatJinjaStyleParameter,
    WorkflowTriggerBlock,
    jinja_sandbox_env,
    render_failure_reason,
    render_failure_record,
)
from skyvern.forge.sdk.workflow.models.parameter import OutputParameter, WorkflowParameter, WorkflowParameterType
from skyvern.forge.sdk.workflow.models.workflow import WorkflowRunStatus
from skyvern.schemas.browser_session_close import BrowserSessionCloseReason
from skyvern.schemas.browser_session_kind import BrowserSessionKind
from skyvern.schemas.browser_settings import BrowserSettings


class CaptureLogger:
    def __init__(self) -> None:
        self.records: list[tuple[str, str, dict[str, Any]]] = []

    def info(self, event: str, **kwargs: Any) -> None:
        self.records.append(("info", event, kwargs))

    def debug(self, event: str, **kwargs: Any) -> None:
        self.records.append(("debug", event, kwargs))


def _make_output_parameter() -> OutputParameter:
    now = datetime.now(timezone.utc)
    return OutputParameter(
        key="__output__",
        output_parameter_id="op_test",
        workflow_id="w_test",
        created_at=now,
        modified_at=now,
    )


def _make_block(**overrides: Any) -> WorkflowTriggerBlock:
    """Create a WorkflowTriggerBlock with sensible defaults."""
    defaults: dict[str, Any] = {
        "label": "test_trigger",
        "workflow_permanent_id": "wpid_test",
        "payload": None,
        "wait_for_completion": True,
        "browser_session_id": None,
        "output_parameter": _make_output_parameter(),
    }
    defaults.update(overrides)
    return WorkflowTriggerBlock(**defaults)


class TestRenderTemplateValue:
    """Test _render_template_value: JSON marker stripping and mid-string guard."""

    def _render(self, block: WorkflowTriggerBlock, value: str, rendered_return: str) -> Any:
        ctx = MagicMock()
        with patch.object(
            WorkflowTriggerBlock,
            "format_block_parameter_template_from_workflow_run_context",
            return_value=rendered_return,
        ):
            return block._render_template_value(value, ctx)

    def test_json_marker_strips_and_parses(self) -> None:
        block = _make_block()
        json_value = f'{_JSON_TYPE_MARKER}{{"key": "val"}}{_JSON_TYPE_MARKER}'
        result = self._render(block, "{{ x | json }}", json_value)
        assert result == {"key": "val"}

    def test_json_marker_with_list(self) -> None:
        block = _make_block()
        json_value = f"{_JSON_TYPE_MARKER}[1, 2, 3]{_JSON_TYPE_MARKER}"
        result = self._render(block, "{{ x | json }}", json_value)
        assert result == [1, 2, 3]

    def test_json_marker_invalid_json_raises(self) -> None:
        block = _make_block()
        json_value = f"{_JSON_TYPE_MARKER}not-valid-json{_JSON_TYPE_MARKER}"
        with pytest.raises(FailedToFormatJinjaStyleParameter):
            self._render(block, "{{ x | json }}", json_value)

    def test_mid_string_json_marker_raises(self) -> None:
        block = _make_block()
        bad_value = f"prefix-{_JSON_TYPE_MARKER}1234{_JSON_TYPE_MARKER}"
        with pytest.raises(FailedToFormatJinjaStyleParameter, match="complete value replacement") as excinfo:
            self._render(block, "prefix-{{ x | json }}", bad_value)
        assert render_failure_record(excinfo.value, lambda value: value) == {
            "kind": "`| json` combined with other text",
            "field": None,
            "expression": None,
            "line": None,
        }


class TestRenderTemplatesInPayload:
    """Test _render_templates_in_payload: recursion through dicts, lists, and non-strings."""

    def _render_payload(self, block: WorkflowTriggerBlock, payload: dict[str, Any]) -> dict[str, Any]:
        ctx = MagicMock()
        with patch.object(
            WorkflowTriggerBlock,
            "format_block_parameter_template_from_workflow_run_context",
            side_effect=lambda v, _ctx, **kw: v,
        ):
            return block._render_templates_in_payload(payload, ctx)

    def test_non_string_values_passthrough(self) -> None:
        block = _make_block()
        result = self._render_payload(block, {"count": 42, "active": True, "data": None})
        assert result == {"count": 42, "active": True, "data": None}

    def test_nested_dict(self) -> None:
        block = _make_block()
        result = self._render_payload(block, {"outer": {"inner": "value"}})
        assert result == {"outer": {"inner": "value"}}

    def test_nested_list(self) -> None:
        block = _make_block()
        result = self._render_payload(block, {"items": ["a", "b", "c"]})
        assert result == {"items": ["a", "b", "c"]}

    def test_deeply_nested_structure(self) -> None:
        block = _make_block()
        payload = {
            "level1": {
                "level2": [
                    {"level3": "deep_value"},
                    [1, 2, "three"],
                ],
            },
        }
        result = self._render_payload(block, payload)
        assert result == payload

    def test_mixed_types_in_list(self) -> None:
        block = _make_block()
        result = self._render_payload(block, {"items": ["str", 42, True, None, {"nested": "dict"}]})
        assert result == {"items": ["str", 42, True, None, {"nested": "dict"}]}


class TestPayloadTemplateRenderError:
    """SKY-9259: broken Jinja2 in payload must surface the key path + template."""

    def _render_payload_live(self, block: WorkflowTriggerBlock, payload: dict[str, Any]) -> dict[str, Any]:
        ctx = MagicMock()
        ctx.values = {}
        ctx.secrets = {}
        ctx.include_secrets_in_templates = False
        ctx.get_block_metadata = MagicMock(return_value={})
        return block._render_templates_in_payload(payload, ctx)

    def test_flat_bad_template_reports_key_and_template(self) -> None:
        block = _make_block()
        bad = "{{ response.data. }}"
        with pytest.raises(PayloadTemplateRenderError) as excinfo:
            self._render_payload_live(block, {"notes": bad})
        err = excinfo.value
        assert err.path == "payload.notes"
        assert err.template == bad
        msg = str(err)
        assert "expected name or number" in msg
        # nosemgrep: incomplete-url-substring-sanitization
        assert "payload.notes" in msg
        assert bad in msg

    def test_nested_dict_path_is_dot_joined(self) -> None:
        block = _make_block()
        bad = "{{ foo..bar }}"
        with pytest.raises(PayloadTemplateRenderError) as excinfo:
            self._render_payload_live(block, {"outer": {"inner": bad}})
        assert excinfo.value.path == "payload.outer.inner"

    def test_list_index_is_bracketed(self) -> None:
        block = _make_block()
        bad = "{{ x.[y] }}"
        with pytest.raises(PayloadTemplateRenderError) as excinfo:
            self._render_payload_live(block, {"items": ["ok", bad, "also_ok"]})
        assert excinfo.value.path == "payload.items[1]"

    def test_deeply_nested_list_and_dict_path(self) -> None:
        block = _make_block()
        bad = "{{ extract.field. }}"
        payload = {"fields": [{"ok": "a"}, {"notes": bad}]}
        with pytest.raises(PayloadTemplateRenderError) as excinfo:
            self._render_payload_live(block, payload)
        assert excinfo.value.path == "payload.fields[1].notes"
        assert excinfo.value.template == bad

    def test_error_is_not_double_wrapped(self) -> None:
        block = _make_block()
        bad = "{{ foo. }}"
        with pytest.raises(PayloadTemplateRenderError) as excinfo:
            self._render_payload_live(block, {"a": {"b": [{"c": bad}]}})
        assert excinfo.value.path == "payload.a.b[0].c"
        assert not isinstance(excinfo.value.original, PayloadTemplateRenderError)

    def test_key_with_dot_is_bracketed(self) -> None:
        block = _make_block()
        bad = "{{ foo. }}"
        with pytest.raises(PayloadTemplateRenderError) as excinfo:
            self._render_payload_live(block, {"user.name": bad})
        assert excinfo.value.path == 'payload["user.name"]'

    def test_key_with_bracket_is_bracketed(self) -> None:
        block = _make_block()
        bad = "{{ foo..bar }}"
        with pytest.raises(PayloadTemplateRenderError) as excinfo:
            self._render_payload_live(block, {"items[0]": bad})
        assert excinfo.value.path == 'payload["items[0]"]'

    def test_key_with_quote_is_json_escaped(self) -> None:
        block = _make_block()
        bad = "{{ foo. }}"
        with pytest.raises(PayloadTemplateRenderError) as excinfo:
            self._render_payload_live(block, {'weird"key': bad})
        assert excinfo.value.path == 'payload["weird\\"key"]'

    @pytest.mark.parametrize("prefix_keys", [["a"], ["k" * 100]])
    def test_failure_reason_never_carries_a_secret_payload_key(self, prefix_keys: list[str]) -> None:
        secret = 'Sec"ret\\Key-Value'
        payload: dict[str, Any] = {secret: "{{ foo. }}"}
        for key in reversed(prefix_keys):
            payload = {key: payload}
        block = _make_block()
        with pytest.raises(PayloadTemplateRenderError) as excinfo:
            self._render_payload_live(block, payload)
        ctx = MagicMock()
        ctx.secrets = {"secret-id": secret}

        reason = render_failure_reason("Failed to resolve templates:", excinfo.value, block.secret_redactor(ctx))

        assert reason.startswith(
            f"Failed to resolve templates: Syntax error in `foo.` (field payload, line 1) at payload.{prefix_keys[0]}"
        )
        assert len(reason) < 200
        for leaked in (secret, json.dumps(secret)[1:-1]):
            assert leaked[:9] not in reason

    def test_good_templates_render_normally(self) -> None:
        # Sanity: live Jinja2 env renders a valid template referencing nothing.
        block = _make_block()
        result = self._render_payload_live(block, {"static": "hello"})
        assert result == {"static": "hello"}
        # And our live render path is actually using Jinja2, not the mocked stub
        # from TestRenderTemplatesInPayload above.
        assert jinja_sandbox_env is not None


class TestPayloadJsonSerialization:
    """Payload templates rendered with plain ``{{var}}`` must emit JSON for dict/list values."""

    def _render_payload_live(
        self,
        block: WorkflowTriggerBlock,
        payload: dict[str, Any],
        values: dict[str, Any],
        credential_ids: dict[str, str] | None = None,
        parameters: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        ctx = MagicMock()
        ctx.values = values
        ctx.parameters = parameters or {}
        ctx.secrets = {}
        ctx.include_secrets_in_templates = False
        ctx.get_block_metadata = MagicMock(return_value={})
        ctx.get_resolved_credential_parameter_id.side_effect = lambda key: (credential_ids or {}).get(key)
        return block._render_templates_in_payload(payload, ctx)

    def test_list_value_renders_as_json(self) -> None:
        block = _make_block()
        parties = [
            {"entity_name": "1061 Realty"},
            {"first_name": "Antonio", "last_name": "Rodriguez"},
        ]
        result = self._render_payload_live(
            block,
            {"parties_to_search": "{{ parties_to_search }}"},
            {"parties_to_search": parties},
        )
        rendered = result["parties_to_search"]
        assert isinstance(rendered, str)
        assert json.loads(rendered) == parties

    def test_dict_value_renders_as_json(self) -> None:
        block = _make_block()
        data = {"key": "value", "nested": {"x": 1}}
        result = self._render_payload_live(
            block,
            {"data": "{{ data }}"},
            {"data": data},
        )
        rendered = result["data"]
        assert isinstance(rendered, str)
        assert json.loads(rendered) == data

    def test_string_value_unchanged(self) -> None:
        block = _make_block()
        result = self._render_payload_live(
            block,
            {"file_number": "{{ file_number }}"},
            {"file_number": "ABC-123"},
        )
        assert result == {"file_number": "ABC-123"}

    def test_credential_id_value_renders_as_raw_id(self) -> None:
        block = _make_block()
        result = self._render_payload_live(
            block,
            {"credentialId": "{{ credentialId }}"},
            {
                "credentialId": {
                    "context": "placeholder",
                    "username": "secret_username",
                    "password": "secret_password",
                }
            },
            credential_ids={"credentialId": "cred_selected"},
        )
        assert result == {"credentialId": "cred_selected"}

    def test_credential_id_json_filter_renders_as_raw_id(self) -> None:
        block = _make_block()
        result = self._render_payload_live(
            block,
            {"credentialId": "{{ credentialId | json }}"},
            {"credentialId": {"context": "placeholder"}},
            credential_ids={"credentialId": "cred_selected"},
        )
        assert result == {"credentialId": "cred_selected"}

    def test_at_will_credential_renders_as_empty_not_none(self) -> None:
        # An at-will credential (credential_id type, no default) that was not provided has no
        # resolved id and a None value. Forwarding it must render "" — not the literal "None",
        # which the child would then try to validate as a credential id.
        block = _make_block()
        now = datetime.now(timezone.utc)
        at_will = WorkflowParameter(
            workflow_parameter_id="wp_cred",
            workflow_parameter_type=WorkflowParameterType.CREDENTIAL_ID,
            workflow_id="wf",
            key="credentialId",
            default_value=None,
            created_at=now,
            modified_at=now,
        )
        result = self._render_payload_live(
            block,
            {"credentialId": "{{ credentialId }}"},
            {"credentialId": None},
            parameters={"credentialId": at_will},
        )
        assert result == {"credentialId": ""}

    def test_int_value_renders_as_decimal_string(self) -> None:
        block = _make_block()
        result = self._render_payload_live(
            block,
            {"count": "{{ count }}"},
            {"count": 42},
        )
        assert result == {"count": "42"}

    def test_json_filter_still_returns_native_typed_value(self) -> None:
        block = _make_block()
        result = self._render_payload_live(
            block,
            {"data": "{{ data | json }}"},
            {"data": {"key": "value"}},
        )
        assert result == {"data": {"key": "value"}}


class TestCheckTriggerDepth:
    """Test _check_trigger_depth: boundary conditions at/above/below MAX_TRIGGER_DEPTH."""

    @pytest.mark.asyncio
    async def test_no_parent_returns_the_run_itself(self) -> None:
        block = _make_block()
        mock_run = MagicMock()
        mock_run.parent_workflow_run_id = None
        with patch("skyvern.forge.sdk.workflow.models.block.app") as mock_app:
            mock_app.DATABASE.workflow_runs.get_workflow_run = AsyncMock(return_value=mock_run)
            root = await block._check_trigger_depth("wr_current")
        assert root == "wr_current"

    @pytest.mark.asyncio
    async def test_single_parent_returns_the_parent(self) -> None:
        block = _make_block()
        run_with_parent = MagicMock()
        run_with_parent.parent_workflow_run_id = "wr_parent"
        run_no_parent = MagicMock()
        run_no_parent.parent_workflow_run_id = None

        with patch("skyvern.forge.sdk.workflow.models.block.app") as mock_app:
            mock_app.DATABASE.workflow_runs.get_workflow_run = AsyncMock(side_effect=[run_with_parent, run_no_parent])
            root = await block._check_trigger_depth("wr_current")
        assert root == "wr_parent"

    @pytest.mark.asyncio
    async def test_depth_at_max_raises(self) -> None:
        block = _make_block()
        runs = []
        for i in range(block.MAX_TRIGGER_DEPTH + 1):
            run = MagicMock()
            run.parent_workflow_run_id = f"wr_parent_{i}" if i < block.MAX_TRIGGER_DEPTH else None
            runs.append(run)

        with patch("skyvern.forge.sdk.workflow.models.block.app") as mock_app:
            mock_app.DATABASE.workflow_runs.get_workflow_run = AsyncMock(side_effect=runs)
            with pytest.raises(InvalidWorkflowDefinition, match="depth exceeds maximum"):
                await block._check_trigger_depth("wr_current")

    @pytest.mark.asyncio
    async def test_depth_just_below_max_succeeds(self) -> None:
        block = _make_block()
        runs = []
        for i in range(block.MAX_TRIGGER_DEPTH):
            run = MagicMock()
            run.parent_workflow_run_id = f"wr_parent_{i}" if i < block.MAX_TRIGGER_DEPTH - 1 else None
            runs.append(run)

        with patch("skyvern.forge.sdk.workflow.models.block.app") as mock_app:
            mock_app.DATABASE.workflow_runs.get_workflow_run = AsyncMock(side_effect=runs)
            root = await block._check_trigger_depth("wr_current")
        assert root == f"wr_parent_{block.MAX_TRIGGER_DEPTH - 2}"

    @pytest.mark.asyncio
    async def test_run_not_found_returns_the_run_id(self) -> None:
        block = _make_block()
        with patch("skyvern.forge.sdk.workflow.models.block.app") as mock_app:
            mock_app.DATABASE.workflow_runs.get_workflow_run = AsyncMock(return_value=None)
            root = await block._check_trigger_depth("wr_nonexistent")
        assert root == "wr_nonexistent"


@pytest.mark.asyncio
async def test_sync_trigger_preserves_parent_feature_flag_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    logger = CaptureLogger()
    monkeypatch.setattr(skyvern_context, "LOG", logger)

    block = _make_block(use_parent_browser_session=True)
    parent_context = SkyvernContext(
        organization_id="org_parent",
        workflow_run_id="wr_parent",
        workflow_permanent_id="wfp_parent",
        root_workflow_run_id="wr_parent",
        run_id="wr_parent",
    )
    skyvern_context.set(parent_context)
    providers_module.record_feature_flag_resolution(
        feature_name="PARENT_BEFORE",
        resolution_kind="enabled",
        resolved_value=True,
    )

    organization = MagicMock()
    organization.organization_id = "org_parent"
    organization.organization_name = "Org Parent"

    async def _setup_workflow_run(**_: Any) -> Any:
        skyvern_context.replace(
            SkyvernContext(
                organization_id="org_parent",
                organization_name="Org Parent",
                workflow_run_id="wr_child",
                workflow_permanent_id="wfp_child",
                root_workflow_run_id="wr_parent",
                run_id="wr_parent",
            )
        )
        workflow_run = MagicMock()
        workflow_run.workflow_run_id = "wr_child"
        workflow_run.workflow_permanent_id = "wfp_child"
        workflow_run.sequential_credential_id = None
        return workflow_run

    async def _execute_workflow(**_: Any) -> Any:
        providers_module.record_feature_flag_resolution(
            feature_name="CHILD_FLAG",
            resolution_kind="enabled",
            resolved_value=False,
        )
        workflow_run = MagicMock()
        workflow_run.status = WorkflowRunStatus.completed
        workflow_run.failure_reason = None
        workflow_run.workflow_id = "wf_child"
        return workflow_run

    monkeypatch.setattr(WorkflowTriggerBlock, "get_workflow_run_context", lambda self, workflow_run_id: MagicMock())
    monkeypatch.setattr(WorkflowTriggerBlock, "format_potential_template_parameters", lambda self, ctx: None)
    monkeypatch.setattr(WorkflowTriggerBlock, "_check_trigger_depth", AsyncMock(return_value="wr_parent"))
    monkeypatch.setattr(WorkflowTriggerBlock, "record_output_parameter_value", AsyncMock())
    monkeypatch.setattr(WorkflowTriggerBlock, "build_block_result", AsyncMock(return_value=MagicMock()))

    try:
        with patch("skyvern.forge.sdk.workflow.models.block.app") as mock_app:
            mock_app.AGENT_FUNCTION = AgentFunction()
            mock_app.DATABASE.organizations.get_organization = AsyncMock(return_value=organization)
            mock_app.WORKFLOW_SERVICE.setup_workflow_run = AsyncMock(side_effect=_setup_workflow_run)
            mock_app.WORKFLOW_SERVICE.execute_workflow = AsyncMock(side_effect=_execute_workflow)
            mock_app.WORKFLOW_SERVICE.get_output_parameter_workflow_run_output_parameter_tuples = AsyncMock(
                return_value=[]
            )

            await block.execute(
                workflow_run_id="wr_parent",
                workflow_run_block_id="wrb_parent",
                organization_id="org_parent",
                browser_session_id="pbs_parent",
            )

        assert skyvern_context.current() is parent_context

        providers_module.record_feature_flag_resolution(
            feature_name="PARENT_AFTER",
            resolution_kind="enabled",
            resolved_value=False,
        )
    finally:
        skyvern_context.reset()

    summary_records = [fields for _, event, fields in logger.records if event == "workflow_feature_flags"]
    assert len(summary_records) == 2
    assert summary_records[0]["workflow_run_id"] == "wr_child"
    assert summary_records[0]["feature_resolutions"] == {"CHILD_FLAG": False}
    assert summary_records[1]["workflow_run_id"] == "wr_parent"
    assert summary_records[1]["feature_resolutions"] == {
        "PARENT_AFTER": False,
        "PARENT_BEFORE": True,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("parent_masks, shown", [(True, "*****"), (False, "sam@x.io")])
async def test_a_parent_with_mask_secrets_on_gets_no_readable_username_from_the_runs_it_waits_for(
    monkeypatch: pytest.MonkeyPatch, parent_masks: bool, shown: str
) -> None:
    """A workflow with Mask Secrets on would return the username that a workflow it triggers has in its output."""
    manager = WorkflowContextManager()
    child_of = {"wr_parent": "wr_middle", "wr_middle": "wr_inner"}
    outputs: dict[str, Any] = {}

    async def _start(run_id: str, parent_id: str | None = None, mask_secrets: bool = False) -> WorkflowRunContext:
        return await manager.initialize_workflow_run_context(
            MagicMock(),
            run_id,
            "t",
            "w",
            "wpid",
            [],
            [],
            [],
            [],
            mask_secrets=mask_secrets,
            parent_workflow_run_id=parent_id,
        )

    async def _trigger(run_id: str) -> None:
        await _make_block(use_parent_browser_session=True).execute(run_id, "wrb", "o_1")

    async def _setup_workflow_run(*, parent_workflow_run_id: str, **_: Any) -> SimpleNamespace:
        return SimpleNamespace(workflow_run_id=child_of[parent_workflow_run_id], sequential_credential_id=None)

    async def _execute_workflow(*, workflow_run_id: str, **_: Any) -> SimpleNamespace:
        if workflow_run_id == "wr_middle":
            await _start("wr_middle", "wr_parent")
            await _trigger("wr_middle")
        else:
            context = await _start("wr_inner", "wr_middle")
            username_id = context.register_secret_value("sam@x.io", suffix="username")
            context._register_username_id(username_id)
            returned = context.without_placeholders(f"for sam@x.io, typed {username_id}")
            outputs["wr_inner"] = context.mask_secrets_in_output(returned)
        return SimpleNamespace(status=WorkflowRunStatus.completed, failure_reason=None, workflow_id="w")

    async def _record(self: WorkflowTriggerBlock, context: Any, run_id: str, value: Any = None) -> None:
        outputs[run_id] = value["outputs"]["result"]

    monkeypatch.setattr(WorkflowTriggerBlock, "_check_trigger_depth", AsyncMock(return_value="wr_parent"))
    monkeypatch.setattr(WorkflowTriggerBlock, "record_output_parameter_value", _record)
    monkeypatch.setattr(WorkflowTriggerBlock, "build_block_result", AsyncMock())
    with patch("skyvern.forge.sdk.workflow.models.block.app") as mock_app:
        mock_app.AGENT_FUNCTION = AgentFunction()
        mock_app.WORKFLOW_CONTEXT_MANAGER = manager
        mock_app.DATABASE.organizations.get_organization = AsyncMock()
        mock_app.WORKFLOW_SERVICE.setup_workflow_run = _setup_workflow_run
        mock_app.WORKFLOW_SERVICE.execute_workflow = _execute_workflow
        mock_app.WORKFLOW_SERVICE.get_output_parameter_workflow_run_output_parameter_tuples = AsyncMock(
            side_effect=lambda workflow_id, workflow_run_id: [
                (SimpleNamespace(key="result"), SimpleNamespace(value=outputs[workflow_run_id]))
            ]
        )
        await _start("wr_parent", mask_secrets=parent_masks)
        await _trigger("wr_parent")

    assert outputs == {run_id: f"for {shown}, typed {shown}" for run_id in ("wr_inner", "wr_middle", "wr_parent")}


@pytest.mark.asyncio
async def test_sync_trigger_fails_closed_when_child_resolves_sequential_credential() -> None:
    # A synchronous trigger child runs inline via execute_workflow — it never queues, never gets a
    # queued_at, and never reaches the Temporal V2 serialization gate. setup_workflow_run still stamps
    # its sequential_credential_id, so a concurrent run sharing that credential would not see it as a
    # blocker (the gate filters queued_at IS NOT NULL). The child must fail closed before it uses the
    # credential — mirroring the scheduled-run fence — instead of running unserialized.
    block = _make_block(browser_session_id="pbs_child")

    child_run = MagicMock()
    child_run.workflow_run_id = "wr_child"
    child_run.workflow_permanent_id = "wfp_child"
    child_run.sequential_credential_id = "cred_a"

    organization = MagicMock()
    organization.organization_id = "org_parent"

    captured: dict[str, Any] = {}

    async def _build_result(**kwargs: Any) -> Any:
        captured["success"] = kwargs.get("success")
        captured["failure_reason"] = kwargs.get("failure_reason")
        return MagicMock()

    with (
        patch("skyvern.forge.sdk.workflow.models.block.app") as mock_app,
        patch.object(WorkflowTriggerBlock, "get_workflow_run_context", lambda self, workflow_run_id: MagicMock()),
        patch.object(WorkflowTriggerBlock, "format_potential_template_parameters", lambda self, ctx: None),
        patch.object(WorkflowTriggerBlock, "_check_trigger_depth", AsyncMock(return_value="wr_parent")),
        patch.object(WorkflowTriggerBlock, "record_output_parameter_value", AsyncMock()),
        patch.object(WorkflowTriggerBlock, "build_block_result", AsyncMock(side_effect=_build_result)),
    ):
        mock_app.AGENT_FUNCTION = AgentFunction()
        mock_app.DATABASE.organizations.get_organization = AsyncMock(return_value=organization)
        mock_app.DATABASE.workflow_run_groups.get_item_by_workflow_run_id = AsyncMock(return_value=None)
        mock_app.WORKFLOW_SERVICE.setup_workflow_run = AsyncMock(return_value=child_run)
        mock_app.WORKFLOW_SERVICE.execute_workflow = AsyncMock()
        mock_app.WORKFLOW_SERVICE.mark_workflow_run_as_failed_if_not_final = AsyncMock()

        await block.execute(
            workflow_run_id="wr_parent",
            workflow_run_block_id="wrb_parent",
            organization_id="org_parent",
            browser_session_id=None,
        )

    mock_app.WORKFLOW_SERVICE.execute_workflow.assert_not_awaited()
    mock_app.WORKFLOW_SERVICE.mark_workflow_run_as_failed_if_not_final.assert_awaited_once()
    assert (
        mock_app.WORKFLOW_SERVICE.mark_workflow_run_as_failed_if_not_final.await_args.kwargs["workflow_run_id"]
        == "wr_child"
    )
    assert captured["success"] is False


async def _run_sync_trigger_fence(
    block: WorkflowTriggerBlock,
    *,
    created_session_id: str | None,
    setup_raises: bool = False,
    target_workflow: SimpleNamespace | None = None,
    session_creations: list[str | None] | None = None,
) -> tuple[MagicMock, dict[str, Any]]:
    child_run = MagicMock()
    child_run.workflow_run_id = "wr_child"
    child_run.workflow_permanent_id = "wfp_child"
    child_run.sequential_credential_id = "cred_a"

    organization = MagicMock()
    organization.organization_id = "org_parent"

    captured: dict[str, Any] = {}

    async def _build_result(**kwargs: Any) -> Any:
        captured["success"] = kwargs.get("success")
        captured["failure_reason"] = kwargs.get("failure_reason")
        return MagicMock()

    with (
        patch("skyvern.forge.sdk.workflow.models.block.app") as mock_app,
        patch.object(WorkflowTriggerBlock, "get_workflow_run_context", lambda self, workflow_run_id: MagicMock()),
        patch.object(WorkflowTriggerBlock, "format_potential_template_parameters", lambda self, ctx: None),
        patch.object(WorkflowTriggerBlock, "_check_trigger_depth", AsyncMock(return_value="wr_parent")),
        patch.object(WorkflowTriggerBlock, "record_output_parameter_value", AsyncMock()),
        patch.object(WorkflowTriggerBlock, "build_block_result", AsyncMock(side_effect=_build_result)),
    ):
        mock_app.AGENT_FUNCTION = AgentFunction()
        mock_app.DATABASE.organizations.get_organization = AsyncMock(return_value=organization)
        mock_app.DATABASE.workflow_run_groups.get_item_by_workflow_run_id = AsyncMock(return_value=None)
        mock_app.DATABASE.workflow_runs.get_workflow_run = AsyncMock(return_value=MagicMock(proxy_location=None))
        created_session = MagicMock()
        created_session.persistent_browser_session_id = created_session_id

        async def _create_session(**_: Any) -> MagicMock:
            if session_creations is not None:
                session_creations.append(created_session_id)
            return created_session

        mock_app.PERSISTENT_SESSIONS_MANAGER.create_session = AsyncMock(side_effect=_create_session)
        mock_app.PERSISTENT_SESSIONS_MANAGER.close_session = AsyncMock()
        if target_workflow is not None:
            mock_app.WORKFLOW_SERVICE.get_workflow_by_permanent_id = AsyncMock(return_value=target_workflow)
        if setup_raises:
            mock_app.WORKFLOW_SERVICE.setup_workflow_run = AsyncMock(side_effect=RuntimeError("setup boom"))
        else:
            mock_app.WORKFLOW_SERVICE.setup_workflow_run = AsyncMock(return_value=child_run)
        mock_app.WORKFLOW_SERVICE.execute_workflow = AsyncMock()
        mock_app.WORKFLOW_SERVICE.mark_workflow_run_as_failed_if_not_final = AsyncMock()

        await block.execute(
            workflow_run_id="wr_parent",
            workflow_run_block_id="wrb_parent",
            organization_id="org_parent",
            browser_session_id=None,
        )

    return mock_app, captured


@pytest.mark.asyncio
async def test_sync_trigger_closes_fresh_session_when_fence_fires() -> None:
    # A sync trigger with no configured/inherited session creates a fresh 30-minute persistent
    # session before setup. When the child resolves a sequential credential, the fail-closed fence
    # must still close that self-created session before returning; otherwise it strands until timeout.
    block = _make_block()

    mock_app, captured = await _run_sync_trigger_fence(block, created_session_id="pbs_fresh")

    assert (
        mock_app.PERSISTENT_SESSIONS_MANAGER.create_session.await_args.kwargs["session_kind"]
        == BrowserSessionKind.workflow_run
    )
    mock_app.WORKFLOW_SERVICE.execute_workflow.assert_not_awaited()
    mock_app.WORKFLOW_SERVICE.mark_workflow_run_as_failed_if_not_final.assert_awaited_once()
    assert captured["success"] is False
    mock_app.PERSISTENT_SESSIONS_MANAGER.close_session.assert_awaited_once_with(
        "org_parent", "pbs_fresh", reason=BrowserSessionCloseReason.aborted
    )

    strict_parent = SkyvernContext(
        organization_id="org_parent",
        workflow_run_id="wr_parent",
        root_workflow_run_id="wr_parent",
        otp_request_id="otpr_strict",
        run_id="wr_parent",
    )
    skyvern_context.set(strict_parent)
    strict_session_creations: list[str | None] = []
    try:
        _strict_app, strict_captured = await _run_sync_trigger_fence(
            block,
            created_session_id="pbs_strict",
            session_creations=strict_session_creations,
        )
    finally:
        skyvern_context.reset()

    assert strict_session_creations == []
    assert strict_captured["success"] is False
    assert "local worker-owned browser" in strict_captured["failure_reason"]


@pytest.mark.asyncio
async def test_sync_trigger_creates_the_child_session_with_the_target_version_timezone() -> None:
    target_workflow = SimpleNamespace(
        workflow_id="w_child_v3",
        browser_type=None,
        workflow_definition=SimpleNamespace(browser_settings=BrowserSettings(timezone_id="Africa/Kampala")),
    )

    mock_app, _ = await _run_sync_trigger_fence(
        _make_block(), created_session_id="pbs_fresh", target_workflow=target_workflow
    )

    create_kwargs = mock_app.PERSISTENT_SESSIONS_MANAGER.create_session.await_args.kwargs
    setup_kwargs = mock_app.WORKFLOW_SERVICE.setup_workflow_run.await_args.kwargs
    assert create_kwargs["browser_settings"].timezone_id == "Africa/Kampala"
    assert create_kwargs["created_for_workflow_run_id"] is not None
    assert create_kwargs["created_for_workflow_run_id"] == setup_kwargs["workflow_run_id"]


@pytest.mark.asyncio
async def test_sync_trigger_does_not_close_configured_session_on_fence() -> None:
    # A block-configured session is owned by the caller, not created here: the fence must not close it.
    block = _make_block(browser_session_id="pbs_child")

    mock_app, captured = await _run_sync_trigger_fence(block, created_session_id="pbs_fresh")

    mock_app.WORKFLOW_SERVICE.mark_workflow_run_as_failed_if_not_final.assert_awaited_once()
    assert captured["success"] is False
    mock_app.PERSISTENT_SESSIONS_MANAGER.close_session.assert_not_awaited()


@pytest.mark.asyncio
async def test_sync_trigger_closes_fresh_session_when_setup_raises() -> None:
    # The pre-existing setup-failure early return shares the leak: cleanup must run there too.
    block = _make_block()

    mock_app, captured = await _run_sync_trigger_fence(block, created_session_id="pbs_fresh", setup_raises=True)

    assert captured["success"] is False
    mock_app.PERSISTENT_SESSIONS_MANAGER.close_session.assert_awaited_once_with(
        "org_parent", "pbs_fresh", reason=BrowserSessionCloseReason.aborted
    )


def _make_parent_context() -> SkyvernContext:
    """A parent workflow-run context seeded with the identity and flag fields a real run carries."""
    return SkyvernContext(
        organization_id="org_parent",
        organization_name="Org Parent",
        task_id="tsk_parent",
        workflow_id="wf_parent",
        workflow_permanent_id="wfp_parent",
        workflow_run_id="wr_parent",
        root_workflow_run_id="wr_parent",
        run_id="wr_parent",
        browser_session_id="pbs_parent",
        copilot_session_id="chat_parent",
        feature_flag_entries={"PARENT_FLAG": True},
        use_flex_llm_routing=True,
    )


def _make_child_identity_context() -> SkyvernContext:
    """The child identity ``run_workflow`` installs via ``skyvern_context.replace`` (service.py)."""
    return SkyvernContext(
        organization_id="org_parent",
        organization_name="Org Parent",
        workflow_id="wf_child",
        workflow_permanent_id="wfp_child",
        workflow_run_id="wr_child",
        root_workflow_run_id="wr_parent",
        run_id="wr_parent",
    )


def _assert_parent_context_intact(parent: SkyvernContext) -> None:
    """The exact parent object is ambient again and none of its fields were mutated."""
    assert skyvern_context.current() is parent
    assert parent.workflow_run_id == "wr_parent"
    assert parent.workflow_id == "wf_parent"
    assert parent.workflow_permanent_id == "wfp_parent"
    assert parent.root_workflow_run_id == "wr_parent"
    assert parent.run_id == "wr_parent"
    assert parent.task_id == "tsk_parent"
    assert parent.browser_session_id == "pbs_parent"
    assert parent.organization_id == "org_parent"
    assert parent.copilot_session_id == "chat_parent"
    assert parent.feature_flag_entries == {"PARENT_FLAG": True}
    assert parent.use_flex_llm_routing is True


async def _run_async_trigger(run_workflow_stub: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    """Execute a fire-and-forget WorkflowTriggerBlock with ``run_workflow`` stubbed.

    Returns ``(build_result_kwargs, record_output_context)`` — the latter captures the ambient
    context at the moment the block records its own output parameter, so a test can assert the
    parent's output is attributed to the parent and not the dispatched child.
    """
    block = _make_block(wait_for_completion=False)

    organization = MagicMock()
    organization.organization_id = "org_parent"
    organization.organization_name = "Org Parent"

    captured: dict[str, Any] = {}
    record_ctx: dict[str, Any] = {}

    async def _build_result(**kwargs: Any) -> Any:
        captured["success"] = kwargs.get("success")
        captured["failure_reason"] = kwargs.get("failure_reason")
        return MagicMock()

    async def _capture_record(*_: Any, **__: Any) -> None:
        record_ctx["ctx"] = skyvern_context.current()

    with (
        patch("skyvern.forge.sdk.workflow.models.block.app") as mock_app,
        patch("skyvern.services.workflow_service.run_workflow", side_effect=run_workflow_stub),
        patch.object(WorkflowTriggerBlock, "get_workflow_run_context", lambda self, workflow_run_id: MagicMock()),
        patch.object(WorkflowTriggerBlock, "format_potential_template_parameters", lambda self, ctx: None),
        patch.object(WorkflowTriggerBlock, "_check_trigger_depth", AsyncMock(return_value="wr_parent")),
        patch.object(WorkflowTriggerBlock, "record_output_parameter_value", AsyncMock(side_effect=_capture_record)),
        patch.object(WorkflowTriggerBlock, "build_block_result", AsyncMock(side_effect=_build_result)),
    ):
        mock_app.AGENT_FUNCTION = AgentFunction()
        mock_app.DATABASE.organizations.get_organization = AsyncMock(return_value=organization)
        mock_app.DATABASE.workflow_run_groups.get_item_by_workflow_run_id = AsyncMock(return_value=None)
        mock_app.DATABASE.workflow_runs.get_workflow_run = AsyncMock(return_value=None)
        await block.execute(
            workflow_run_id="wr_parent",
            workflow_run_block_id="wrb_parent",
            organization_id="org_parent",
            browser_session_id=None,
        )
    return captured, record_ctx


@pytest.mark.asyncio
async def test_async_trigger_restores_parent_context_on_success() -> None:
    # The fire-and-forget branch calls run_workflow, which replaces the ambient context with the
    # child's identity (service.py setup_workflow_run). Without a scope the child identity survives
    # the await and mislabels the parent's remaining execution; the dispatch must be scoped like the
    # synchronous branch so the exact parent object is ambient again afterward.
    parent = _make_parent_context()
    child_identity = _make_child_identity_context()
    parent.otp_request_id = "otpr_async_child"
    child_identity.otp_request_id = "otpr_async_child"
    observed: dict[str, Any] = {}

    async def _run_workflow(**_: Any) -> Any:
        observed["entry"] = skyvern_context.current()
        skyvern_context.replace(child_identity)
        observed["after_replace"] = skyvern_context.current()
        result = MagicMock()
        result.workflow_run_id = "wr_child"
        return result

    skyvern_context.set(parent)
    try:
        captured, record_ctx = await _run_async_trigger(_run_workflow)

        # Dispatch runs under its own child scope — never the parent object.
        assert observed["entry"] is not None
        assert observed["entry"] is not parent
        assert observed["entry"].otp_request_id == "otpr_async_child"
        assert observed["after_replace"] is child_identity
        # Dispatch succeeded and the parent's output was recorded under the restored parent.
        assert captured["success"] is True
        assert record_ctx["ctx"] is parent
        _assert_parent_context_intact(parent)
    finally:
        skyvern_context.reset()


@pytest.mark.asyncio
async def test_async_trigger_restores_parent_context_on_dispatch_exception() -> None:
    # A dispatch failure after run_workflow has already mutated the context must still restore the
    # parent before the failure is recorded, so the parent's failure output is attributed correctly.
    parent = _make_parent_context()
    child_identity = _make_child_identity_context()

    async def _run_workflow(**_: Any) -> Any:
        skyvern_context.replace(child_identity)
        raise RuntimeError("dispatch boom")

    skyvern_context.set(parent)
    try:
        captured, record_ctx = await _run_async_trigger(_run_workflow)

        assert captured["success"] is False
        assert captured["failure_reason"] is not None
        assert "Failed to dispatch triggered workflow" in captured["failure_reason"]
        assert record_ctx["ctx"] is parent
        _assert_parent_context_intact(parent)
    finally:
        skyvern_context.reset()


@pytest.mark.asyncio
async def test_async_trigger_restores_parent_context_on_cancellation() -> None:
    # Cancellation raised mid-dispatch must propagate unchanged (never swallowed by the except
    # Exception clause or a finally) while the parent context is still restored.
    parent = _make_parent_context()
    child_identity = _make_child_identity_context()

    async def _run_workflow(**_: Any) -> Any:
        skyvern_context.replace(child_identity)
        raise asyncio.CancelledError()

    skyvern_context.set(parent)
    try:
        with pytest.raises(asyncio.CancelledError):
            await _run_async_trigger(_run_workflow)
        _assert_parent_context_intact(parent)
    finally:
        skyvern_context.reset()


@pytest.mark.asyncio
async def test_nested_async_triggers_isolate_each_level() -> None:
    # Root dispatches a child which, in-process, dispatches a grandchild. Each dispatch must see its
    # own scope, and LIFO restoration must return to the child level after the grandchild unwinds and
    # to the root object after the child unwinds.
    root = _make_parent_context()
    child_identity = _make_child_identity_context()
    grandchild_identity = SkyvernContext(
        organization_id="org_parent",
        organization_name="Org Parent",
        workflow_id="wf_grandchild",
        workflow_permanent_id="wfp_grandchild",
        workflow_run_id="wr_grandchild",
        root_workflow_run_id="wr_parent",
        run_id="wr_parent",
    )

    inner_block = _make_block(wait_for_completion=False)
    observed: dict[str, Any] = {}
    calls = {"n": 0}

    async def _nested_run_workflow(**_: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            observed["root_entry"] = skyvern_context.current()
            skyvern_context.replace(child_identity)
            observed["root_after_replace"] = skyvern_context.current()
            await inner_block.execute(
                workflow_run_id="wr_child",
                workflow_run_block_id="wrb_child",
                organization_id="org_parent",
                browser_session_id=None,
            )
            observed["root_after_inner"] = skyvern_context.current()
            result = MagicMock()
            result.workflow_run_id = "wr_child"
            return result
        observed["child_entry"] = skyvern_context.current()
        skyvern_context.replace(grandchild_identity)
        result = MagicMock()
        result.workflow_run_id = "wr_grandchild"
        return result

    skyvern_context.set(root)
    try:
        captured, _ = await _run_async_trigger(_nested_run_workflow)

        assert calls["n"] == 2
        assert captured["success"] is True
        # Every dispatch level runs under a scope distinct from the others.
        assert observed["root_entry"] is not root
        assert observed["root_after_replace"] is child_identity
        assert observed["child_entry"] is not root
        assert observed["child_entry"] is not child_identity
        # LIFO restoration: back to the child level after the grandchild unwinds.
        assert observed["root_after_inner"] is child_identity
        # And back to the exact root object after the child dispatch unwinds.
        _assert_parent_context_intact(root)
    finally:
        skyvern_context.reset()


class TestValidatePayloadTemplates:
    """Save-time Jinja2 parse check for workflow_trigger.payload."""

    def test_valid_templates_pass(self) -> None:
        block = _make_block(payload={"a": "{{ ok }}", "b": "{{ x.y[0] }}", "c": "literal"})
        block.validate_payload_templates()

    def test_double_dot_raises_with_path_and_template(self) -> None:
        block = _make_block(payload={"file_url": "{{ x..y }}"})
        with pytest.raises(PayloadTemplateSyntaxError) as excinfo:
            block.validate_payload_templates()
        assert excinfo.value.path == "payload.file_url"
        assert excinfo.value.template == "{{ x..y }}"
        assert excinfo.value.block_label == "test_trigger"

    def test_nested_dict_path_is_dot_joined(self) -> None:
        block = _make_block(payload={"outer": {"inner": "{{ x..y }}"}})
        with pytest.raises(PayloadTemplateSyntaxError) as excinfo:
            block.validate_payload_templates()
        assert excinfo.value.path == "payload.outer.inner"

    def test_list_index_is_bracketed(self) -> None:
        block = _make_block(payload={"fields": [{"notes": "{{ x..y }}"}]})
        with pytest.raises(PayloadTemplateSyntaxError) as excinfo:
            block.validate_payload_templates()
        assert excinfo.value.path == "payload.fields[0].notes"

    def test_non_string_values_passthrough(self) -> None:
        block = _make_block(payload={"n": 42, "b": True, "none": None, "list": [1, 2]})
        block.validate_payload_templates()

    def test_none_payload_is_noop(self) -> None:
        block = _make_block(payload=None)
        block.validate_payload_templates()


class TestServiceWiresValidatePayloadTemplates:
    """The save-path validator must reject a workflow whose trigger payload has bad Jinja.

    Calls WorkflowService._validate_payload_templates directly: it's a static method
    that takes a WorkflowDefinition - no DB / org fixtures needed.
    """

    def _definition(self, payload: Any) -> Any:
        from skyvern.forge.sdk.workflow.models.workflow import WorkflowDefinition

        block = _make_block(label="trigger_test", payload=payload)
        return WorkflowDefinition(parameters=[], blocks=[block])

    def test_static_validator_raises_on_double_dot_payload(self) -> None:
        from skyvern.forge.sdk.workflow.service import WorkflowService

        with pytest.raises(PayloadTemplateSyntaxError) as excinfo:
            WorkflowService._validate_payload_templates(self._definition({"file_url": "{{ x..y }}"}))
        assert excinfo.value.path == "payload.file_url"
        assert excinfo.value.block_label == "trigger_test"

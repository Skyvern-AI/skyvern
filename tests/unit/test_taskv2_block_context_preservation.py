from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from structlog.testing import capture_logs

from skyvern.config import settings
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.core.skyvern_context import SkyvernContext
from skyvern.forge.sdk.experimentation import providers as providers_module
from skyvern.services import task_v2_service
from skyvern.webeye import real_browser_manager
from skyvern.webeye.browser_artifacts import BrowserArtifacts
from skyvern.webeye.browser_engine import BrowserEngineMetadata, BrowserEngineSelection
from skyvern.webeye.navigation import _proxy_policy_refused_navigation
from skyvern.webeye.proxy_refusal_receipts import BROWSER_PROXY_REFUSALS
from skyvern.webeye.real_browser_manager import RealBrowserManager


class CaptureLogger:
    def __init__(self) -> None:
        self.records: list[tuple[str, str, dict[str, Any]]] = []

    def info(self, event: str, **kwargs: Any) -> None:
        self.records.append(("info", event, kwargs))

    def debug(self, event: str, **kwargs: Any) -> None:
        self.records.append(("debug", event, kwargs))


@pytest.fixture(autouse=True)
def reset_context() -> None:
    skyvern_context.reset()
    yield
    skyvern_context.reset()


def test_scoped_child_context_preserves_parent_loop_internal_state():
    """Nested child scopes should not clobber the parent's loop state."""
    original_state = {"downloaded_file_signatures_before_iteration": [("a.pdf", "abc", "https://files/a.pdf")]}
    original_context = SkyvernContext(
        organization_id="org_1",
        workflow_run_id="wr_1",
        run_id="wr_1",
        loop_internal_state=original_state,
    )
    skyvern_context.set(original_context)

    with skyvern_context.scoped(
        SkyvernContext(
            organization_id="org_child",
            workflow_run_id="wr_child",
            workflow_permanent_id="wfp_child",
            task_v2_id="tsk_v2_child",
            run_id="wr_1",
        )
    ):
        current_context = skyvern_context.ensure_context()
        assert current_context.workflow_run_id == "wr_child"
        assert current_context.loop_internal_state is None

    result_context = skyvern_context.current()
    assert result_context.loop_internal_state is not None
    assert result_context.loop_internal_state == original_state


def test_scoped_child_context_restores_parent_and_flushes_child_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    logger = CaptureLogger()
    monkeypatch.setattr(skyvern_context, "LOG", logger)

    parent_context = SkyvernContext(
        organization_id="org_parent",
        workflow_run_id="wr_parent",
        workflow_permanent_id="wfp_parent",
        step_id="step_parent",
        script_id="script_parent",
        run_id="wr_parent",
    )
    skyvern_context.set(parent_context)

    child_context = SkyvernContext(
        organization_id="org_child",
        workflow_run_id="wr_child",
        workflow_permanent_id="wfp_child",
        task_v2_id="tsk_v2_child",
        run_id="wr_parent",
    )

    with skyvern_context.scoped(child_context):
        current_context = skyvern_context.ensure_context()
        assert current_context.workflow_run_id == "wr_child"
        assert current_context.step_id is None
        assert current_context.script_id is None

        providers_module.record_feature_flag_resolution(
            feature_name="TEST_FLAG",
            resolution_kind="enabled",
            resolved_value=True,
        )

    restored_context = skyvern_context.ensure_context()
    assert restored_context is parent_context
    assert restored_context.workflow_run_id == "wr_parent"
    assert restored_context.workflow_permanent_id == "wfp_parent"
    assert restored_context.step_id == "step_parent"
    assert restored_context.script_id == "script_parent"

    assert logger.records == [
        (
            "info",
            "workflow_feature_flags",
            {
                "organization_id": "org_child",
                "workflow_run_id": "wr_child",
                "workflow_permanent_id": "wfp_child",
                "task_v2_id": "tsk_v2_child",
                "run_id": "wr_parent",
                "feature_resolutions": {"TEST_FLAG": True},
                "service_name": settings.OTEL_SERVICE_NAME,
            },
        )
    ]


def test_scoped_child_summary_does_not_fragment_parent_summary(monkeypatch: pytest.MonkeyPatch) -> None:
    logger = CaptureLogger()
    monkeypatch.setattr(skyvern_context, "LOG", logger)

    parent_context = SkyvernContext(
        organization_id="org_parent",
        workflow_run_id="wr_parent",
        workflow_permanent_id="wfp_parent",
        run_id="wr_parent",
    )
    skyvern_context.set(parent_context)
    providers_module.record_feature_flag_resolution(
        feature_name="PARENT_BEFORE",
        resolution_kind="enabled",
        resolved_value=True,
    )

    with skyvern_context.scoped(
        SkyvernContext(
            organization_id="org_child",
            workflow_run_id="wr_child",
            workflow_permanent_id="wfp_child",
            task_v2_id="tsk_v2_child",
            run_id="wr_parent",
        )
    ):
        providers_module.record_feature_flag_resolution(
            feature_name="CHILD_FLAG",
            resolution_kind="enabled",
            resolved_value=False,
        )

    providers_module.record_feature_flag_resolution(
        feature_name="PARENT_AFTER",
        resolution_kind="enabled",
        resolved_value=False,
    )
    skyvern_context.reset()

    assert logger.records == [
        (
            "info",
            "workflow_feature_flags",
            {
                "organization_id": "org_child",
                "workflow_run_id": "wr_child",
                "workflow_permanent_id": "wfp_child",
                "task_v2_id": "tsk_v2_child",
                "run_id": "wr_parent",
                "feature_resolutions": {"CHILD_FLAG": False},
                "service_name": settings.OTEL_SERVICE_NAME,
            },
        ),
        (
            "info",
            "workflow_feature_flags",
            {
                "organization_id": "org_parent",
                "workflow_run_id": "wr_parent",
                "workflow_permanent_id": "wfp_parent",
                "run_id": "wr_parent",
                "feature_resolutions": {
                    "PARENT_AFTER": False,
                    "PARENT_BEFORE": True,
                },
                "service_name": settings.OTEL_SERVICE_NAME,
            },
        ),
    ]


def test_replace_flushes_existing_context_before_overwrite(monkeypatch: pytest.MonkeyPatch) -> None:
    logger = CaptureLogger()
    monkeypatch.setattr(skyvern_context, "LOG", logger)

    original_context = SkyvernContext(
        organization_id="org_original",
        workflow_run_id="wr_original",
        workflow_permanent_id="wfp_original",
        run_id="wr_original",
    )
    skyvern_context.set(original_context)
    providers_module.record_feature_flag_resolution(
        feature_name="ORIGINAL_FLAG",
        resolution_kind="value",
        resolved_value="variant-a",
    )

    replacement_context = SkyvernContext(
        organization_id="org_replacement",
        workflow_run_id="wr_replacement",
        workflow_permanent_id="wfp_replacement",
        run_id="wr_replacement",
    )
    skyvern_context.replace(replacement_context)

    assert logger.records == [
        (
            "info",
            "workflow_feature_flags",
            {
                "organization_id": "org_original",
                "workflow_run_id": "wr_original",
                "workflow_permanent_id": "wfp_original",
                "run_id": "wr_original",
                "feature_resolutions": {"ORIGINAL_FLAG": "variant-a"},
                "service_name": settings.OTEL_SERVICE_NAME,
            },
        )
    ]
    assert skyvern_context.current() is replacement_context


@pytest.mark.asyncio
async def test_task_v2_keeps_browser_refusals_across_initialization_and_run(monkeypatch: pytest.MonkeyPatch) -> None:
    loop_state = {"downloaded_file_signatures_before_iteration": [("a.pdf", "abc", "https://files/a.pdf")]}
    browser_context = MagicMock()
    refusals: dict[str, tuple[float, int, str]] = {}
    BROWSER_PROXY_REFUSALS[browser_context] = refusals
    parent_context = SkyvernContext(
        organization_id="org_parent",
        organization_name="Parent Org",
        org_default_llm_key="CUSTOM_LLM_oat_parent_smart",
        org_default_secondary_llm_key="CUSTOM_LLM_oat_parent_fast",
        workflow_run_id="wr_parent",
        root_workflow_run_id="wr_root",
        run_id="wr_parent",
        loop_internal_state=loop_state,
    )
    skyvern_context.set(parent_context)

    task_v2 = SimpleNamespace(
        observer_cruise_id="tsk_v2_child",
        organization_id="org_parent",
        workflow_id="wf_child",
        workflow_run_id="wr_child",
        error_code_mapping=None,
        otp_request_id=None,
    )
    captured_contexts: list[SkyvernContext] = []

    async def fake_run_task_v2_helper(**_: Any) -> tuple[object, object, object]:
        current_context = skyvern_context.ensure_context()
        captured_contexts.append(current_context)
        refusals["bank.example"] = (123.0, 452, "blocked")
        assert await _proxy_policy_refused_navigation(
            "https://bank.example/",
            "net::ERR_TUNNEL_CONNECTION_FAILED",
            since_wall=122.0,
            browser_context=browser_context,
        )
        return (
            SimpleNamespace(workflow_id="wf_child"),
            SimpleNamespace(parent_workflow_run_id=None, browser_address=None),
            task_v2,
        )

    monkeypatch.setattr(task_v2_service, "run_task_v2_helper", fake_run_task_v2_helper)

    with patch("skyvern.services.task_v2_service.app") as mock_app:
        mock_app.WORKFLOW_SERVICE.get_workflow_run = AsyncMock(return_value=SimpleNamespace(otp_request_id=None))
        mock_app.DATABASE.observer.create_task_v2 = AsyncMock(return_value=task_v2)
        mock_app.DATABASE.observer.update_task_v2 = AsyncMock(return_value=task_v2)
        mock_app.WORKFLOW_SERVICE.create_empty_workflow = AsyncMock(
            return_value=SimpleNamespace(
                workflow_id="wf_child", workflow_permanent_id="wfp_child", title="Child workflow"
            )
        )

        async def replace_context(**_: Any) -> object:
            current = skyvern_context.ensure_context()
            skyvern_context.replace(
                SkyvernContext(
                    organization_id="org_parent",
                    workflow_run_id="wr_child",
                    root_workflow_run_id=current.root_workflow_run_id,
                    run_id=current.run_id,
                    loop_internal_state=current.loop_internal_state,
                )
            )
            return SimpleNamespace(workflow_run_id="wr_child")

        mock_app.WORKFLOW_SERVICE.setup_workflow_run = AsyncMock(side_effect=replace_context)
        mock_app.DATABASE.observer.get_task_v2 = AsyncMock(return_value=task_v2)
        mock_app.WORKFLOW_SERVICE.clean_up_workflow = AsyncMock()
        organization = SimpleNamespace(
            organization_id="org_parent",
            organization_name="Parent Org",
            default_llm_key="CUSTOM_LLM_oat_smart",
            default_secondary_llm_key="CUSTOM_LLM_oat_fast",
            created_at=None,
        )
        await task_v2_service.initialize_task_v2(
            organization=organization, user_prompt="Open a page", parent_workflow_run_id="wr_parent"
        )
        initialized_context = skyvern_context.ensure_context()
        assert initialized_context is not parent_context
        result = await task_v2_service.run_task_v2(
            organization=organization,
            task_v2_id="tsk_v2_child",
        )

    assert result is task_v2
    assert len(captured_contexts) == 1
    child_context = captured_contexts[0]
    assert child_context.run_id == "wr_parent"
    assert child_context.root_workflow_run_id == "wr_root"
    assert child_context.org_default_llm_key == "CUSTOM_LLM_oat_smart"
    assert child_context.org_default_secondary_llm_key == "CUSTOM_LLM_oat_fast"
    assert child_context.loop_internal_state == loop_state
    assert child_context.loop_internal_state is not loop_state
    assert skyvern_context.current() is initialized_context
    assert BROWSER_PROXY_REFUSALS[browser_context] is refusals


@pytest.mark.asyncio
async def test_run_task_v2_browser_creation_reports_request_to_ready_latency(monkeypatch: pytest.MonkeyPatch) -> None:
    skyvern_context.set(SkyvernContext(organization_id="org_parent", workflow_run_id="wr_parent", run_id="wr_parent"))
    task_v2 = SimpleNamespace(
        observer_cruise_id="tsk_v2_child",
        workflow_id=None,
        workflow_run_id=None,
        otp_request_id=None,
    )
    manager = RealBrowserManager()
    selection = BrowserEngineSelection(
        name="playwright",
        start_driver=AsyncMock(return_value=MagicMock(stop=AsyncMock())),
        error_type=Exception,
        timeout_error_type=TimeoutError,
        metadata=BrowserEngineMetadata(name="playwright", version=None),
        selection_reason="test",
    )

    async def acquire_browser(**_: Any) -> tuple[None, None, object]:
        await manager._create_browser_state(workflow_run_id="wr_child", organization_id="org_parent")
        return None, None, task_v2

    monkeypatch.setattr(task_v2_service, "run_task_v2_helper", acquire_browser)
    with (
        patch("skyvern.services.task_v2_service.app") as mock_app,
        patch.object(manager, "get_or_resolve_engine_selection", AsyncMock(return_value=selection)),
        patch.object(
            real_browser_manager.BrowserContextFactory,
            "create_browser_context",
            AsyncMock(return_value=(MagicMock(), BrowserArtifacts(), None)),
        ),
        capture_logs() as logs,
    ):
        mock_app.DATABASE.observer.get_task_v2 = AsyncMock(return_value=task_v2)
        await task_v2_service.run_task_v2(
            organization=SimpleNamespace(
                organization_id="org_parent",
                organization_name="Parent Org",
                default_llm_key=None,
                default_secondary_llm_key=None,
                created_at=None,
            ),
            task_v2_id="tsk_v2_child",
        )

    acquired = [entry for entry in logs if entry.get("browser_runtime_event") == "acquire_result"]
    assert [(entry["workflow_run_id"], entry["outcome"]) for entry in acquired] == [("wr_child", "success")]
    assert acquired[0]["browser_request_to_ready_seconds"] >= 0

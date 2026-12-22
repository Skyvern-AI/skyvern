import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from skyvern.forge.sdk.artifact.models import ArtifactType
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.core.skyvern_context import MODEL_HIDDEN_PLACEHOLDER, SkyvernContext
from skyvern.forge.sdk.schemas.har_evidence import HarEvidence, HarEvidenceAvailability
from skyvern.forge.sdk.workflow import context_manager as context_manager_module
from skyvern.forge.sdk.workflow import service as workflow_service_module
from skyvern.forge.sdk.workflow.context_manager import WorkflowContextManager
from skyvern.forge.sdk.workflow.service import WorkflowService
from skyvern.utils.secret_redaction import REDACTED_SECRET_PLACEHOLDER

SECRET = "hunter2secret"
RUNTIME_SECRET = "runtime-otp-999111"
WORKFLOW_RUN_ID = "wr_secret_redaction"


def _har_bytes(secret: str = SECRET) -> bytes:
    return json.dumps(
        {
            "log": {
                "entries": [
                    {
                        "request": {
                            "url": f"https://example.test/path?token={secret}&q={secret}",
                            "headers": [
                                {"name": "Authorization", "value": f"Bearer {secret}"},
                                {"name": "X-Safe", "value": "safe"},
                            ],
                            "cookies": [{"name": "session", "value": secret}],
                            # No name rule reaches these, so only a value scrub removes the secret.
                            "postData": {"mimeType": "text/plain", "text": f"code {secret}"},
                        },
                        "response": {"headers": [], "cookies": []},
                    }
                ]
            }
        }
    ).encode()


def _fake_app(
    har_data: bytes = b"",
    browser_log: bytes = b"",
    redaction_enabled: bool = True,
    runtime_secret_values: set[str] | None = None,
) -> SimpleNamespace:
    captured_hars: list[bytes] = []

    async def _capture_har(*, har_data: bytes, **_: object) -> HarEvidence:
        captured_hars.append(har_data)
        return HarEvidence.unavailable(HarEvidenceAvailability.not_collected)

    return SimpleNamespace(
        BROWSER_MANAGER=SimpleNamespace(
            get_har_data=AsyncMock(return_value=har_data),
            get_browser_console_log=AsyncMock(return_value=browser_log),
        ),
        ARTIFACT_MANAGER=SimpleNamespace(
            create_artifact=AsyncMock(return_value="artifact_1"),
            create_task_archive=AsyncMock(return_value="archive_1"),
        ),
        WORKFLOW_CONTEXT_MANAGER=SimpleNamespace(
            secret_redaction_enabled_for_run=Mock(return_value=redaction_enabled),
            get_secret_values_for_run=Mock(return_value={SECRET}),
            saved_credential_values_for_run=Mock(return_value=set()),
            runtime_secret_values_for_artifacts=Mock(return_value=set(runtime_secret_values or set())),
        ),
        AGENT_FUNCTION=SimpleNamespace(on_run_har_captured=AsyncMock(side_effect=_capture_har)),
        captured_hars=captured_hars,
    )


def _workflow_objects() -> tuple[SimpleNamespace, SimpleNamespace, SimpleNamespace, SimpleNamespace]:
    browser_state = SimpleNamespace(browser_context=None, browser_artifacts=SimpleNamespace(traces_dir=None))
    last_step = SimpleNamespace(step_id="step_1", task_id="task_1")
    workflow = SimpleNamespace(workflow_id="wf_1")
    workflow_run = SimpleNamespace(workflow_run_id=WORKFLOW_RUN_ID, organization_id="org_1", browser_session_id=None)
    return browser_state, last_step, workflow, workflow_run


@pytest.mark.asyncio
async def test_persist_browser_console_log_redacts_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_app = _fake_app(browser_log=f"console leaked {SECRET}".encode())
    monkeypatch.setattr(workflow_service_module, "app", fake_app)

    browser_state, last_step, workflow, workflow_run = _workflow_objects()
    service = WorkflowService()

    await service.persist_browser_console_log(browser_state, last_step, workflow, workflow_run)

    fake_app.WORKFLOW_CONTEXT_MANAGER.get_secret_values_for_run.assert_called_once_with(WORKFLOW_RUN_ID)
    fake_app.WORKFLOW_CONTEXT_MANAGER.runtime_secret_values_for_artifacts.assert_not_called()
    fake_app.ARTIFACT_MANAGER.create_artifact.assert_awaited_once()
    artifact_kwargs = fake_app.ARTIFACT_MANAGER.create_artifact.await_args.kwargs
    stored_data = artifact_kwargs["data"]

    assert artifact_kwargs["artifact_type"] == ArtifactType.BROWSER_CONSOLE_LOG
    assert REDACTED_SECRET_PLACEHOLDER.encode() in stored_data
    assert SECRET.encode() not in stored_data


@pytest.mark.asyncio
async def test_persist_browser_console_log_redacts_runtime_secret_when_not_opted_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_app = _fake_app(
        browser_log=f"console leaked {RUNTIME_SECRET}".encode(),
        redaction_enabled=False,
        runtime_secret_values={RUNTIME_SECRET},
    )
    monkeypatch.setattr(workflow_service_module, "app", fake_app)

    browser_state, last_step, workflow, workflow_run = _workflow_objects()
    service = WorkflowService()

    await service.persist_browser_console_log(browser_state, last_step, workflow, workflow_run)

    fake_app.WORKFLOW_CONTEXT_MANAGER.get_secret_values_for_run.assert_not_called()
    fake_app.ARTIFACT_MANAGER.create_artifact.assert_awaited_once()
    artifact_kwargs = fake_app.ARTIFACT_MANAGER.create_artifact.await_args.kwargs
    stored_data = artifact_kwargs["data"]

    assert REDACTED_SECRET_PLACEHOLDER.encode() in stored_data
    assert RUNTIME_SECRET.encode() not in stored_data


@pytest.mark.asyncio
async def test_bundled_debug_artifacts_redact_har_and_console_log(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_app = _fake_app(har_data=_har_bytes(), browser_log=f"console leaked {SECRET}".encode())
    monkeypatch.setattr(workflow_service_module, "app", fake_app)

    browser_state, last_step, workflow, workflow_run = _workflow_objects()
    service = WorkflowService()

    await service._persist_debug_artifacts_bundled(browser_state, last_step, workflow, workflow_run)

    fake_app.WORKFLOW_CONTEXT_MANAGER.runtime_secret_values_for_artifacts.assert_not_called()
    fake_app.ARTIFACT_MANAGER.create_task_archive.assert_awaited_once()
    entries = fake_app.ARTIFACT_MANAGER.create_task_archive.await_args.kwargs["entries"]
    _, har_data = entries["har.har"]
    _, browser_log = entries["browser_console.log"]

    assert REDACTED_SECRET_PLACEHOLDER.encode() in har_data
    assert REDACTED_SECRET_PLACEHOLDER.encode() in browser_log
    assert SECRET.encode() not in har_data
    assert SECRET.encode() not in browser_log


@pytest.mark.asyncio
async def test_bundled_debug_artifacts_hand_antibot_the_live_har_when_not_opted_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Antibot joins HAR entry URLs to live page URLs, so a default run's HAR reaches it unscrubbed;
    # the artifact manager scrubs the stored copy.
    original_har = _har_bytes()
    original_log = f"console leaked {SECRET}".encode()
    fake_app = _fake_app(har_data=original_har, browser_log=original_log, redaction_enabled=False)
    monkeypatch.setattr(workflow_service_module, "app", fake_app)
    monkeypatch.setattr(workflow_service_module.settings, "ENABLE_SECRET_ARTIFACT_REDACTION", True)

    browser_state, last_step, workflow, workflow_run = _workflow_objects()
    service = WorkflowService()

    await service._persist_debug_artifacts_bundled(browser_state, last_step, workflow, workflow_run)

    entries = fake_app.ARTIFACT_MANAGER.create_task_archive.await_args.kwargs["entries"]
    assert fake_app.captured_hars == [original_har]
    assert f"?token={SECRET}".encode() in fake_app.captured_hars[0]
    assert entries["har.har"] == (ArtifactType.HAR, original_har)
    assert entries["browser_console.log"] == (ArtifactType.BROWSER_CONSOLE_LOG, original_log)


@pytest.mark.asyncio
async def test_bundled_debug_artifacts_redact_runtime_secret_when_not_opted_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_app = _fake_app(
        har_data=_har_bytes(RUNTIME_SECRET),
        browser_log=f"console leaked {RUNTIME_SECRET}".encode(),
        redaction_enabled=False,
        runtime_secret_values={RUNTIME_SECRET},
    )
    monkeypatch.setattr(workflow_service_module, "app", fake_app)

    browser_state, last_step, workflow, workflow_run = _workflow_objects()
    service = WorkflowService()

    await service._persist_debug_artifacts_bundled(browser_state, last_step, workflow, workflow_run)

    fake_app.WORKFLOW_CONTEXT_MANAGER.get_secret_values_for_run.assert_not_called()
    entries = fake_app.ARTIFACT_MANAGER.create_task_archive.await_args.kwargs["entries"]
    _, har_data = entries["har.har"]
    _, browser_log = entries["browser_console.log"]

    assert REDACTED_SECRET_PLACEHOLDER.encode() in har_data
    assert REDACTED_SECRET_PLACEHOLDER.encode() in browser_log
    assert RUNTIME_SECRET.encode() not in har_data
    assert RUNTIME_SECRET.encode() not in browser_log


@pytest.mark.asyncio
async def test_runtime_secret_values_for_artifacts_respects_global_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    # The runtime-only floor is gated on the global kill switch alone (no per-run opt-in), mirroring
    # the bare-task principle in WorkflowContextManager.get_secret_values_for_run.
    monkeypatch.setattr(context_manager_module.settings, "ENABLE_SECRET_ARTIFACT_REDACTION", True)
    context = SkyvernContext(organization_id="org_1")
    context.register_secret_value(RUNTIME_SECRET)
    skyvern_context.set(context)
    try:
        manager = WorkflowContextManager()
        assert manager.runtime_secret_values_for_artifacts() == {RUNTIME_SECRET}

        monkeypatch.setattr(context_manager_module.settings, "ENABLE_SECRET_ARTIFACT_REDACTION", False)
        assert manager.runtime_secret_values_for_artifacts() == set()
    finally:
        skyvern_context.reset()

    monkeypatch.setattr(context_manager_module.settings, "ENABLE_SECRET_ARTIFACT_REDACTION", True)
    assert skyvern_context.current() is None
    assert WorkflowContextManager().runtime_secret_values_for_artifacts() == set()


def test_hide_from_model_returns_same_object_when_nothing_matches() -> None:
    context = SkyvernContext()
    text = "nothing sensitive here"
    assert context.hide_from_model(text) is text


def test_hide_from_model_replaces_longest_registered_value_first() -> None:
    # A shorter registered value that is a substring of a longer one (the bare token
    # inside the full magic-link URL) must not fragment the longer replacement.
    context = SkyvernContext()
    context.register_secret_value("token=abc123", hide_from_model=True)
    context.register_secret_value("abc123", hide_from_model=True)
    assert context.hide_from_model("url has token=abc123 in it") == f"url has {MODEL_HIDDEN_PLACEHOLDER} in it"


def test_register_secret_value_hide_from_model_populates_both_sets() -> None:
    context = SkyvernContext()
    context.register_secret_value("https://example.test/magic?token=abc", hide_from_model=True)
    context.register_secret_value("123456")
    assert context.runtime_secret_values == {"https://example.test/magic?token=abc", "123456"}
    assert context.model_hidden_values == {"https://example.test/magic?token=abc"}


def test_model_hidden_values_is_per_task_not_process_global() -> None:
    first = SkyvernContext()
    first.register_secret_value("https://example.test/magic?token=abc", hide_from_model=True)
    skyvern_context.set(first)
    try:
        assert skyvern_context.current() is first
    finally:
        skyvern_context.reset()

    assert skyvern_context.current() is None
    assert SkyvernContext().model_hidden_values == set()


_SHORT_RUNTIME_CODE = "482913"


def _ungated_secret_lookup_only(
    _workflow_run_id: str | None, *, respect_artifact_redaction_flag: bool = True
) -> set[str]:
    if respect_artifact_redaction_flag:
        raise AssertionError("gated set must not be consulted")
    # The real ungated lookup includes the task's runtime codes.
    return {_SHORT_RUNTIME_CODE}


@pytest.mark.parametrize("scrub_all_runs", [False, True])
def test_task_artifact_gate_floors_runtime_secret_for_har_and_console(
    monkeypatch: pytest.MonkeyPatch, scrub_all_runs: bool
) -> None:
    # Task-level HAR/console persistence goes through scrub_run_bytes; a mask-off
    # workflow must still have runtime-resolved secrets floored there.
    from skyvern.utils import run_data_scrub as run_data_scrub_module

    fake_app = SimpleNamespace(
        WORKFLOW_CONTEXT_MANAGER=SimpleNamespace(
            artifact_redaction_enabled=Mock(return_value=False),
            get_secret_values_for_run=_ungated_secret_lookup_only,
            saved_credential_values_for_run=Mock(return_value=set()),
            runtime_secret_values_for_artifacts=Mock(return_value={_SHORT_RUNTIME_CODE}),
        )
    )
    monkeypatch.setattr(run_data_scrub_module, "app", fake_app)
    monkeypatch.setattr(run_data_scrub_module.settings, "ENABLE_ARTIFACT_VALUE_SCRUB_ALL_RUNS", scrub_all_runs)
    skyvern_context.set(SkyvernContext(workflow_run_id=WORKFLOW_RUN_ID))
    try:
        har_out = run_data_scrub_module.scrub_run_bytes_sync(
            ArtifactType.HAR, _har_bytes(_SHORT_RUNTIME_CODE), WORKFLOW_RUN_ID
        )
        console_out = run_data_scrub_module.scrub_run_bytes_sync(
            ArtifactType.BROWSER_CONSOLE_LOG, f"code={_SHORT_RUNTIME_CODE}".encode(), WORKFLOW_RUN_ID
        )
        llm_out = run_data_scrub_module.scrub_run_bytes_sync(
            ArtifactType.LLM_REQUEST, f"code={_SHORT_RUNTIME_CODE}".encode(), WORKFLOW_RUN_ID
        )
    finally:
        skyvern_context.reset()
    assert _SHORT_RUNTIME_CODE.encode() not in har_out
    assert _SHORT_RUNTIME_CODE.encode() not in console_out
    # The short runtime code stays on browser diagnostics only, so a V3-only code scrub is not widened.
    assert llm_out == f"code={_SHORT_RUNTIME_CODE}".encode()


@pytest.mark.parametrize(
    ("artifact_type", "kill_switch_on"), [(ArtifactType.BROWSER_CONSOLE_LOG, True), (ArtifactType.HAR, False)]
)
def test_task_artifact_gate_untouched_when_no_runtime_secrets(
    monkeypatch: pytest.MonkeyPatch, artifact_type: ArtifactType, kill_switch_on: bool
) -> None:
    from skyvern.utils import run_data_scrub as run_data_scrub_module

    monkeypatch.setattr(run_data_scrub_module.settings, "ENABLE_SECRET_ARTIFACT_REDACTION", kill_switch_on)
    fake_app = SimpleNamespace(
        WORKFLOW_CONTEXT_MANAGER=SimpleNamespace(
            artifact_redaction_enabled=Mock(return_value=False),
            runtime_secret_values_for_artifacts=Mock(return_value=set()),
        )
    )
    monkeypatch.setattr(run_data_scrub_module, "app", fake_app)
    monkeypatch.setattr(run_data_scrub_module.settings, "ENABLE_ARTIFACT_VALUE_SCRUB_ALL_RUNS", False)
    payload = _har_bytes(SECRET) if artifact_type == ArtifactType.HAR else f"console {SECRET}".encode()
    out = run_data_scrub_module.scrub_run_bytes_sync(artifact_type, payload, WORKFLOW_RUN_ID)
    assert out == payload

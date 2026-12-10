"""``_connect_to_cdp_browser`` stamps ``needs_cdp_frame_publisher``.

It is the single chokepoint for remote-CDP creation here — ``cdp-connect``
always, plus ``chromium-headless`` / ``chromium-headful`` when
``browser_address`` is set — so one stamp there covers every remote-CDP path.
Ordinary local creators leave the marker False; the factory does not
auto-stamp.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import structlog
from playwright.async_api import BrowserContext, Locator, Page

from skyvern.config import settings
from skyvern.exceptions import UnknownErrorWhileCreatingBrowserContext
from skyvern.forge.agent_functions import AgentFunction
from skyvern.forge.sdk.artifact.storage.base import BaseStorage, BrowserProfileSnapshot
from skyvern.forge.sdk.artifact.storage.local import LocalStorage
from skyvern.forge.sdk.encrypt.files import ArtifactDecryptionError
from skyvern.forge.sdk.streaming.registries import DeferredCloseParams, _run_stream_finalizer
from skyvern.forge.sdk.workflow.models.code_block_recorder import RecordingPage
from skyvern.webeye import browser_factory as factory_module
from skyvern.webeye import display_recorder as dr
from skyvern.webeye.browser_artifacts import BrowserArtifacts, VideoArtifact
from skyvern.webeye.browser_factory import BrowserContextFactory
from skyvern.webeye.playwright_input import playwright_input_defaults_for_page
from skyvern.webeye.profile_cookie_merge import write_signin_cookies
from skyvern.webeye.real_browser_state import RealBrowserState
from skyvern.webeye.session_cookies import SESSION_COOKIES_FILENAME, read_persisted_session_cookies
from tests.unit._chrome_profile_fixtures import history_row_counts, write_profile_with_prior_download
from tests.unit.forge.sdk.artifact.storage.test_helpers import artifact_root


@pytest.mark.asyncio
async def test_connect_to_cdp_browser_stamps_marker(monkeypatch: pytest.MonkeyPatch) -> None:
    """The chokepoint stamps; every remote-CDP path inherits the marker."""
    fake_context = MagicMock()
    fake_browser = MagicMock()
    fake_browser.contexts = [fake_context]

    monkeypatch.setattr(
        factory_module,
        "_connect_over_cdp_with_diagnostics",
        AsyncMock(return_value=fake_browser),
    )

    _, browser_artifacts, _ = await factory_module._connect_to_cdp_browser(
        playwright=MagicMock(),
        remote_browser_url="ws://remote.example/cdp",
    )

    assert browser_artifacts.needs_cdp_frame_publisher is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "creator_name",
    ["_create_headless_chromium", "_create_headful_chromium", "_create_cdp_connection_browser"],
)
async def test_oss_creators_validate_caller_browser_address(
    monkeypatch: pytest.MonkeyPatch,
    creator_name: str,
) -> None:
    connect = AsyncMock(return_value=(MagicMock(), MagicMock(), None))
    monkeypatch.setattr(factory_module, "_connect_to_cdp_browser", connect)

    await getattr(factory_module, creator_name)(
        playwright=MagicMock(),
        browser_address="wss://browser.example.test/devtools/browser/id",
    )

    assert connect.await_args.kwargs["validate_browser_address"] is True


@pytest.mark.asyncio
async def test_cdp_connect_creator_trusts_configured_browser_address(monkeypatch: pytest.MonkeyPatch) -> None:
    connect = AsyncMock(return_value=(MagicMock(), MagicMock(), None))
    monkeypatch.setattr(factory_module, "_connect_to_cdp_browser", connect)
    monkeypatch.setattr(factory_module.settings, "BROWSER_TYPE", "cdp-connect")
    monkeypatch.setattr(factory_module.settings, "CHROME_EXECUTABLE_PATH", None)

    await factory_module._create_cdp_connection_browser(playwright=MagicMock())

    assert connect.await_args.kwargs["validate_browser_address"] is False


class _Context:
    """A created context with nothing on it; unlike object(), it can be weakly referenced, as a real one can."""


@pytest.mark.asyncio
async def test_ordinary_local_creator_leaves_marker_false(monkeypatch: pytest.MonkeyPatch) -> None:
    """The factory does not auto-stamp; a local creator's marker stays False."""

    async def _local_creator(playwright: Any, **kwargs: Any) -> tuple[Any, BrowserArtifacts, None]:
        return _Context(), BrowserArtifacts(), None

    monkeypatch.setattr(factory_module, "restore_session_cookies", AsyncMock())
    monkeypatch.setattr(factory_module, "restore_banked_cookies", AsyncMock())
    monkeypatch.setattr(factory_module, "set_browser_console_log", lambda **_: None)
    monkeypatch.setattr(factory_module, "set_popup_video_listener", lambda **_: None)
    monkeypatch.setattr(factory_module, "set_download_file_listener", lambda **_: None)
    monkeypatch.setattr(factory_module, "set_dialog_handler", lambda **_: None)

    class _FakeAgentFunction:
        async def setup_browser_context_extensions(self, **_: Any) -> None:
            return None

        async def should_apply_banked_cookies(self, organization_id: str | None) -> bool:
            return False

        def on_browser_context_abandoned(self, browser_context: Any) -> None:
            return None

    class _FakeApp:
        AGENT_FUNCTION = _FakeAgentFunction()

    monkeypatch.setattr(factory_module, "app", _FakeApp())

    BrowserContextFactory.register_type("test-local", _local_creator)
    monkeypatch.setattr(factory_module.settings, "BROWSER_TYPE", "test-local")

    _, artifacts, _ = await BrowserContextFactory.create_browser_context(playwright=object())

    assert artifacts.needs_cdp_frame_publisher is False


def _factory_harness(monkeypatch: pytest.MonkeyPatch, *, storage: BaseStorage | None = None) -> None:
    monkeypatch.setattr(factory_module, "restore_session_cookies", AsyncMock())
    monkeypatch.setattr(factory_module, "restore_banked_cookies", AsyncMock())
    monkeypatch.setattr(factory_module, "set_browser_console_log", lambda **_: None)
    monkeypatch.setattr(factory_module, "set_popup_video_listener", lambda **_: None)
    monkeypatch.setattr(factory_module, "set_download_file_listener", lambda **_: None)
    monkeypatch.setattr(factory_module, "set_dialog_handler", lambda **_: None)

    class _FakeAgentFunction:
        async def setup_browser_context_extensions(self, **_: Any) -> None:
            return None

        async def should_apply_banked_cookies(self, organization_id: str | None) -> bool:
            return False

        def on_browser_context_abandoned(self, browser_context: Any) -> None:
            return None

        get_run_target_browser = AgentFunction().get_run_target_browser

    monkeypatch.setattr(
        factory_module,
        "app",
        SimpleNamespace(
            AGENT_FUNCTION=_FakeAgentFunction(), STORAGE=storage if storage is not None else MagicMock(spec=BaseStorage)
        ),
    )


@pytest.mark.parametrize(
    "recorder, eligible, expect_listener",
    [
        (None, True, True),  # eligible but acquisition REFUSED -> real call site MUST register Playwright fallback
        (object(), False, False),  # whole-display recorder acquired -> suppress Playwright (no dual recording)
    ],
    ids=["refused_registers_fallback", "acquired_suppresses"],
)
@pytest.mark.asyncio
async def test_create_browser_context_gates_playwright_video_on_acquired_recorder(
    monkeypatch: pytest.MonkeyPatch, recorder: object | None, eligible: bool, expect_listener: bool
) -> None:
    """Drives the REAL create_browser_context call site: the Playwright video listener registers iff no
    whole-display recorder was acquired, so an eligible-but-refused acquisition still falls back to Playwright."""
    listener = MagicMock()
    _factory_harness(monkeypatch)
    monkeypatch.setattr(factory_module, "set_popup_video_listener", listener)
    monkeypatch.setattr(factory_module, "attach_only_enforcing", lambda: False)

    async def _creator(playwright: Any, **kwargs: Any) -> tuple[Any, BrowserArtifacts, None]:
        artifacts = BrowserArtifacts()
        artifacts.local_display_recording_eligible = eligible
        artifacts._display_recorder = recorder
        return MagicMock(), artifacts, None

    BrowserContextFactory.register_type("test-recorder-gate", _creator)
    monkeypatch.setattr(factory_module.settings, "BROWSER_TYPE", "test-recorder-gate")

    await BrowserContextFactory.create_browser_context(playwright=object())

    assert listener.called is expect_listener


@pytest.mark.asyncio
async def test_factory_restores_sign_in_seed_with_banked_cookies_off(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    write_signin_cookies(str(tmp_path), [{"name": "sid", "value": "1", "domain": "portal.example.com", "path": "/"}])
    context = MagicMock()
    context.add_cookies = AsyncMock()

    async def _creator(playwright: Any, **kwargs: Any) -> tuple[Any, BrowserArtifacts, None]:
        return context, BrowserArtifacts(browser_session_dir=str(tmp_path)), None

    _factory_harness(monkeypatch)
    BrowserContextFactory.register_type("test-signin-seed", _creator)
    monkeypatch.setattr(factory_module.settings, "BROWSER_TYPE", "test-signin-seed")

    await BrowserContextFactory.create_browser_context(playwright=object())

    assert [c["name"] for c in context.add_cookies.await_args.args[0]] == ["sid"]
    factory_module.restore_banked_cookies.assert_not_awaited()


@pytest.mark.asyncio
async def test_factory_registers_authoritative_playwright_input_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    context = MagicMock()

    async def _creator(playwright: Any, **kwargs: Any) -> tuple[Any, BrowserArtifacts, None]:
        return context, BrowserArtifacts(), None

    _factory_harness(monkeypatch)
    register_defaults = MagicMock()
    monkeypatch.setattr(factory_module, "register_playwright_input_context", register_defaults)
    BrowserContextFactory.register_type("test-input-defaults", _creator)
    monkeypatch.setattr(factory_module.settings, "BROWSER_TYPE", "test-input-defaults")

    await BrowserContextFactory.create_browser_context(playwright=object())

    register_defaults.assert_called_once_with(context, strict_selectors=False)


@pytest.mark.asyncio
async def test_factory_preserves_context_strictness_for_recorder_omitted_strict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    context = MagicMock(spec=BrowserContext)
    raw_page = MagicMock(spec=Page)
    raw_page.context = context
    strict_locator = MagicMock(spec=Locator)
    strict_locator.page = raw_page
    strict_locator.first = MagicMock(spec=Locator)
    raw_page.locator.return_value = strict_locator

    async def _creator(playwright: Any, **kwargs: Any) -> tuple[Any, BrowserArtifacts, None]:
        assert kwargs["strict_selectors"] is True
        return context, BrowserArtifacts(), None

    _factory_harness(monkeypatch)
    strategy_aware_input = AsyncMock()
    monkeypatch.setattr(
        "skyvern.forge.sdk.workflow.models.code_block_recorder.strategy_aware_input",
        strategy_aware_input,
    )
    BrowserContextFactory.register_type("test-strict-input-defaults", _creator)
    monkeypatch.setattr(factory_module.settings, "BROWSER_TYPE", "test-strict-input-defaults")

    await BrowserContextFactory.create_browser_context(playwright=object(), strict_selectors=True)
    recording_page = RecordingPage(
        raw_page,
        strategy_aware_typing=True,
        playwright_input_defaults=playwright_input_defaults_for_page(raw_page),
    )

    await recording_page.fill("#multiple", "value")

    strategy_aware_input.assert_awaited_once_with(
        strict_locator,
        "value",
        clear=True,
        timeout=30_000,
    )


@pytest.mark.asyncio
async def test_factory_warns_when_requested_profile_not_applied(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _profile_blind_creator(playwright: Any, **kwargs: Any) -> tuple[Any, BrowserArtifacts, None]:
        # Mirrors remote/vendor creators: accepts browser_profile_id but never applies it.
        return _Context(), BrowserArtifacts(), None

    _factory_harness(monkeypatch)
    log = MagicMock()
    monkeypatch.setattr(factory_module, "LOG", log)

    BrowserContextFactory.register_type("test-profile-blind", _profile_blind_creator)
    monkeypatch.setattr(factory_module.settings, "BROWSER_TYPE", "test-profile-blind")

    await BrowserContextFactory.create_browser_context(
        playwright=object(), browser_profile_id="bp_x", organization_id="o_x"
    )

    assert any("not applied" in str(call.args[0]) for call in log.warning.call_args_list)


@pytest.mark.asyncio
async def test_factory_stays_quiet_when_requested_profile_applied(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _profile_applying_creator(playwright: Any, **kwargs: Any) -> tuple[Any, BrowserArtifacts, None]:
        return _Context(), BrowserArtifacts(applied_browser_profile_id=str(kwargs.get("browser_profile_id"))), None

    _factory_harness(monkeypatch)
    log = MagicMock()
    monkeypatch.setattr(factory_module, "LOG", log)

    BrowserContextFactory.register_type("test-profile-applying", _profile_applying_creator)
    monkeypatch.setattr(factory_module.settings, "BROWSER_TYPE", "test-profile-applying")

    await BrowserContextFactory.create_browser_context(
        playwright=object(), browser_profile_id="bp_x", organization_id="o_x"
    )

    assert not any("not applied" in str(call.args[0]) for call in log.warning.call_args_list)


@pytest.mark.asyncio
async def test_headless_chromium_stamps_applied_browser_profile_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    from skyvern.forge import app

    monkeypatch.setattr(
        app.STORAGE,
        "retrieve_browser_profile_snapshot",
        AsyncMock(return_value=BrowserProfileSnapshot(str(tmp_path / "profile"))),
    )
    monkeypatch.setattr(BrowserContextFactory, "update_chromium_browser_preferences", MagicMock())
    monkeypatch.setattr(
        BrowserContextFactory,
        "build_browser_args",
        MagicMock(return_value={"record_har_path": str(tmp_path / "h.har")}),
    )
    monkeypatch.setattr(factory_module, "initialize_download_dir", lambda: str(tmp_path / "downloads"))
    playwright = MagicMock()
    playwright.chromium.launch_persistent_context = AsyncMock(return_value=MagicMock())

    _, artifacts, _ = await factory_module._create_headless_chromium(
        playwright,
        browser_profile_id="bp_test",
        organization_id="o_test",
    )
    assert artifacts.applied_browser_profile_id == "bp_test"

    # Storage miss: the creator falls back to a temp dir and the field stays None.
    monkeypatch.setattr(app.STORAGE, "retrieve_browser_profile_snapshot", AsyncMock(return_value=None))
    monkeypatch.setattr(factory_module, "make_run_temp_directory", lambda **_: str(tmp_path / "fresh"))
    _, artifacts_no_profile, _ = await factory_module._create_headless_chromium(
        playwright,
        browser_profile_id="bp_test",
        organization_id="o_test",
    )
    assert artifacts_no_profile.applied_browser_profile_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("read_only", "case"),
    [
        pytest.param(False, "legacy", id="legacy-writable"),
        pytest.param(True, "legacy", id="legacy-read-only"),
        pytest.param(False, "headless", id="encrypted-headless"),
        pytest.param(False, "headful", id="encrypted-headful"),
        pytest.param(True, "headless", id="encrypted-read-only"),
        pytest.param(False, "launch-failure", id="encrypted-launch-fallback"),
        pytest.param(False, "restore-failure", id="encrypted-restore-failure"),
        pytest.param(False, "close-failure", id="encrypted-unclean-close"),
        pytest.param(False, "workflow", id="encrypted-workflow-owned-save"),
        pytest.param(False, "relaunch", id="encrypted-workflow-relaunch"),
        pytest.param(False, "relaunch-empty", id="encrypted-workflow-relaunch-empty-jar"),
        pytest.param(False, "relaunch-failure", id="encrypted-workflow-relaunch-failure"),
        pytest.param(False, "relaunch-cancel", id="encrypted-workflow-relaunch-cancelled"),
        pytest.param(False, "stream", id="encrypted-stream-deferred-close"),
        pytest.param(False, "session", id="encrypted-persistent-owner"),
    ],
)
async def test_headless_chromium_runs_only_a_read_only_profile_on_a_copy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, read_only: bool, case: str
) -> None:
    monkeypatch.setattr(settings, "BROWSER_SESSION_BASE_PATH", str(tmp_path / "sessions"))
    monkeypatch.setattr(settings, "TEMP_PATH", str(tmp_path / "temp"))
    if case != "legacy":
        await _assert_encrypted_profile_close(monkeypatch, tmp_path, read_only, case)
        return
    monkeypatch.setattr(settings, "SKYVERN_ENCRYPT_BROWSER_PROFILES", False)
    stored = tmp_path / "sessions" / "o_test" / "profiles" / "bp_test"
    (stored / "Default").mkdir(parents=True)
    (stored / "Default" / "Cookies").write_text("session=saved")
    storage = LocalStorage()
    monkeypatch.setattr(factory_module.app, "STORAGE", storage)
    monkeypatch.setattr(BrowserContextFactory, "update_chromium_browser_preferences", MagicMock())
    monkeypatch.setattr(
        BrowserContextFactory,
        "build_browser_args",
        MagicMock(return_value={"record_har_path": str(tmp_path / "h.har")}),
    )
    monkeypatch.setattr(factory_module, "initialize_download_dir", lambda: str(tmp_path / "downloads"))
    playwright = MagicMock()
    playwright.chromium.launch_persistent_context = AsyncMock(return_value=MagicMock())

    context, artifacts, cleanup = await factory_module._create_headless_chromium(
        playwright,
        browser_profile_id="bp_test",
        organization_id="o_test",
        profile_read_only=read_only,
    )

    assert artifacts.applied_browser_profile_id == "bp_test"
    assert not artifacts.capture_requires_encryption(context)
    browser_dir = Path(str(artifacts.browser_session_dir))
    assert (browser_dir.resolve() == stored.resolve()) is not read_only
    assert (browser_dir / "Default" / "Cookies").read_text() == "session=saved"
    if cleanup is not None:
        await cleanup()
    assert browser_dir.exists() is not read_only
    assert (stored / "Default" / "Cookies").read_text() == "session=saved"


async def _assert_encrypted_profile_close(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, read_only: bool, case: str
) -> None:
    restore_session_cookies = factory_module.restore_session_cookies
    storage = LocalStorage()
    _factory_harness(monkeypatch, storage=storage)
    monkeypatch.setattr(factory_module, "restore_session_cookies", restore_session_cookies)
    monkeypatch.setattr(factory_module, "prepare_local_display_recording", AsyncMock())
    monkeypatch.setattr(settings, "BROWSER_TYPE", "chromium-headful" if case == "headful" else "chromium-headless")
    monkeypatch.setattr(settings, "SKYVERN_ARTIFACT_ENCRYPTION_KEYS", (artifact_root(),))
    monkeypatch.setattr(settings, "SKYVERN_ENCRYPT_BROWSER_PROFILES", True)
    source = tmp_path / "source"
    (source / "Default").mkdir(parents=True)
    (source / "Default" / "Preferences").write_text("{}")
    session_cookie = {"name": "session", "value": "before", "domain": "fixture.invalid", "path": "/", "expires": -1}
    (source / SESSION_COOKIES_FILENAME).write_text(json.dumps([session_cookie]))
    await storage.store_browser_profile("o_test", "bp_test", str(source))
    (sealed,) = (tmp_path / "sessions" / "o_test" / "profiles").iterdir()
    original = sealed.read_bytes()
    monkeypatch.setattr(settings, "SKYVERN_ENCRYPT_BROWSER_PROFILES", False)

    playwright = _stub_local_launch(monkeypatch, tmp_path)
    playwright.stop = AsyncMock()
    context = MagicMock()
    jar: list[dict] = []
    context.add_cookies = AsyncMock(side_effect=jar.extend)
    context.cookies = AsyncMock(side_effect=lambda: list(jar))
    launched_path: Path | None = None
    launches: list[Path] = []
    previous_browser_closed = False
    replacement_started = asyncio.Event()

    async def launch(**kwargs: Any) -> Any:
        nonlocal launched_path
        launched_path = Path(kwargs["user_data_dir"])
        launches.append(launched_path)
        if len(launches) > 1 and case.startswith("relaunch"):
            assert previous_browser_closed
            assert (launched_path / "Default" / "Local Storage" / "fixture").read_text() == "live localStorage"
            assert not jar  # A new browser context starts without the predecessor's in-memory cookie jar.
            replacement_started.set()
            if len(launches) == 2 and case == "relaunch-failure":
                raise RuntimeError("replacement launch failed")
            if len(launches) == 2 and case == "relaunch-cancel":
                await asyncio.Future()
            return replacement_context
        if case == "launch-failure" and (launched_path / SESSION_COOKIES_FILENAME).exists():
            raise RuntimeError("unable to open database file")
        return context

    async def close() -> None:
        nonlocal previous_browser_closed
        if case.startswith("relaunch"):
            previous_browser_closed = True
            jar.clear()
        if case == "close-failure":
            raise RuntimeError("close failed")
        assert launched_path is not None
        (launched_path / "browser-close-flush").write_text("closed")

    context.close = AsyncMock(side_effect=close)
    replacement_context = MagicMock()
    replacement_context.pages = []
    replacement_context.add_cookies = context.add_cookies
    replacement_context.cookies = context.cookies
    replacement_context.close = AsyncMock()
    replacement_context.new_page = AsyncMock(return_value=MagicMock())
    playwright.chromium.launch_persistent_context = AsyncMock(side_effect=launch)
    kwargs = {"browser_profile_id": "bp_test", "organization_id": "o_test", "profile_read_only": read_only}
    if case == "restore-failure":
        sealed.write_bytes(original[:-1])
        with pytest.raises(UnknownErrorWhileCreatingBrowserContext) as error:
            await BrowserContextFactory.create_browser_context(playwright, **kwargs)
        assert isinstance(error.value.__cause__, ArtifactDecryptionError)
        assert launched_path is None and sealed.read_bytes() == original[:-1]
        return

    context, artifacts, cleanup = await BrowserContextFactory.create_browser_context(
        playwright,
        workflow_run_id="wr_test" if case in {"workflow", "stream"} or case.startswith("relaunch") else None,
        browser_session_id="pbs_test" if case == "session" else None,
        **kwargs,
    )
    assert launched_path is not None
    assert artifacts.capture_requires_encryption(context) is (case != "launch-failure")
    if case != "launch-failure":
        assert jar == [session_cookie]
    rotated = {**session_cookie, "value": "rotated"}
    jar[:] = [rotated]
    state = RealBrowserState(
        pw=playwright, browser_context=context, browser_artifacts=artifacts, browser_cleanup=cleanup
    )
    if case.startswith("relaunch"):
        from skyvern.forge.sdk.workflow import service as workflow_service

        monkeypatch.setattr(workflow_service, "app", SimpleNamespace(STORAGE=storage))

        local_state = launched_path / "Default" / "Local Storage" / "fixture"
        local_state.parent.mkdir()
        local_state.write_text("live localStorage")
        if case == "relaunch-empty":
            jar.clear()
        expected_jar = list(jar)
        artifacts.record_seed_profile_state([session_cookie], "original-etag")
        artifacts._run_performed_fresh_login = True
        original_cleanup = state.browser_cleanup
        assert await state.close_current_open_page()
        assert read_persisted_session_cookies(str(launched_path)) == expected_jar

        async def replace() -> None:
            await state.check_and_fix_state(workflow_run_id="wr_test", **kwargs_for_relaunch)

        kwargs_for_relaunch = {"browser_profile_id": "bp_test", "organization_id": "o_test"}
        if case == "relaunch-failure":
            with pytest.raises(UnknownErrorWhileCreatingBrowserContext):
                await replace()
        elif case == "relaunch-cancel":
            task = asyncio.create_task(replace())
            await asyncio.wait_for(replacement_started.wait(), 5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        if case in {"relaunch-failure", "relaunch-cancel"}:
            assert state.browser_artifacts is artifacts and state.browser_cleanup is original_cleanup
            assert artifacts._local_profile_working_dir == str(launched_path)
            assert launched_path.exists() and sealed.read_bytes() == original
        await replace()
        assert all(path == launches[0] for path in launches)
        assert jar == expected_jar
        active = state.browser_artifacts
        assert active is not artifacts and artifacts._local_profile_working_dir is None
        assert active._seed_profile_encrypted and active._seed_profile_etag == "original-etag"
        assert active.capture_requires_encryption(replacement_context)
        assert active._capture_profile_seed == (replacement_context, True)
        assert active._seed_cookie_snapshot == [session_cookie] and active._run_performed_fresh_login
        assert active._local_profile_workflow_pending and not active._local_profile_context_closed
        assert sealed.read_bytes() == original
        assert await state.close()
        assert active._local_profile_context_closed and launched_path.exists()
        # Run the normal sink writer after browser close, as workflow cleanup does.
        run = SimpleNamespace(
            workflow_run_id="wr_test",
            organization_id="o_test",
            browser_sink_profile_id="bp_test",
            browser_profile_id="bp_test",
            browser_seed_source="picked",
        )
        from skyvern.forge.sdk.db.enums import WorkflowRunStatus

        await workflow_service.WorkflowService()._persist_run_sink_profile_if_needed(
            workflow_run=run,
            browser_state=state,
            close_browser_on_completion=True,
            effective_workflow_run_status=WorkflowRunStatus.completed,
            first_credential_save=False,
        )
        saved = await storage.retrieve_browser_profile_snapshot("o_test", "bp_test")
        assert saved and saved.encrypted
        assert read_persisted_session_cookies(saved.directory) == expected_jar
        assert (Path(saved.directory) / local_state.relative_to(launched_path)).read_text() == "live localStorage"
        return
    if case == "stream":
        from skyvern.forge import app

        await state.close(close_browser_on_completion=False)
        assert launched_path.exists()
        artifacts._local_profile_workflow_pending = False
        pages = {"wr_test": state}
        monkeypatch.setattr(app, "BROWSER_MANAGER", SimpleNamespace(pages=pages, evict_page=pages.pop))
        await _run_stream_finalizer("wr_test", DeferredCloseParams(True, None))
    else:
        await state.close()

    saved = await storage.retrieve_browser_profile("o_test", "bp_test")
    assert saved is not None
    if read_only or case in {"close-failure", "launch-failure", "workflow", "stream", "session"}:
        assert sealed.read_bytes() == original
        assert read_persisted_session_cookies(saved) == [session_cookie]
    else:
        assert read_persisted_session_cookies(saved) == [rotated]
        assert (Path(saved) / "browser-close-flush").read_text() == "closed"
    if case not in {"launch-failure", "workflow"}:
        assert not launched_path.exists()
    if case == "workflow":
        assert (launched_path / "browser-close-flush").exists()


@pytest.mark.asyncio
async def test_bootstrap_error_propagates_unwrapped_but_other_errors_are_wrapped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A creator's ``BrowserEngineBootstrapError`` (the narrow engine-boot marker) must reach the
    acquisition boundary unchanged so it can drive a one-hop engine fallback; an ordinary creator error
    is still wrapped in ``UnknownErrorWhileCreatingBrowserContext`` as before."""
    from skyvern.exceptions import UnknownErrorWhileCreatingBrowserContext
    from skyvern.webeye.browser_engine import BrowserEngineBootstrapError

    async def _bootstrap_failing_creator(playwright: Any, **kwargs: Any) -> tuple[Any, Any, None]:
        raise BrowserEngineBootstrapError("rustwright launch failed")

    async def _generic_failing_creator(playwright: Any, **kwargs: Any) -> tuple[Any, Any, None]:
        raise RuntimeError("some unrelated context failure")

    BrowserContextFactory.register_type("test-bootstrap-fail", _bootstrap_failing_creator)
    BrowserContextFactory.register_type("test-generic-fail", _generic_failing_creator)

    monkeypatch.setattr(factory_module.settings, "BROWSER_TYPE", "test-bootstrap-fail")
    with pytest.raises(BrowserEngineBootstrapError):
        await BrowserContextFactory.create_browser_context(playwright=object())

    monkeypatch.setattr(factory_module.settings, "BROWSER_TYPE", "test-generic-fail")
    with pytest.raises(UnknownErrorWhileCreatingBrowserContext):
        await BrowserContextFactory.create_browser_context(playwright=object())


@pytest.mark.asyncio
async def test_headful_creator_releases_recorder_when_launch_is_cancelled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    # P1: a Temporal cancel (BaseException) landing on the pending launch_persistent_context must release the
    # already-started whole-display recorder — otherwise the bridge+ffmpeg keep recording and the display flock
    # and _REGISTRY entry leak pod-wide. RED at head: except-Exception does not catch CancelledError.
    monkeypatch.setattr(factory_module, "make_run_temp_directory", lambda **_: str(tmp_path / "ud"))
    monkeypatch.setattr(factory_module, "initialize_download_dir", lambda: str(tmp_path / "dl"))
    monkeypatch.setattr(BrowserContextFactory, "update_chromium_browser_preferences", MagicMock())
    monkeypatch.setattr(
        BrowserContextFactory,
        "build_browser_args",
        MagicMock(return_value={"record_har_path": str(tmp_path / "h.har")}),
    )

    rec = dr.DisplayRecorder(
        display=":99",
        owner_id="wr_t1",
        process=SimpleNamespace(returncode=0),  # already exited: stop() completes without signalling
        lock_fd=-1,
        video_artifact=VideoArtifact(video_path=str(tmp_path / "r.mp4")),
    )
    dr._REGISTRY[(":99", "wr_t1")] = rec

    async def _fake_prepare(browser_args: dict, browser_artifacts: BrowserArtifacts, **_: Any) -> None:
        browser_artifacts._display_recorder = rec
        browser_artifacts.video_artifacts = [rec.video_artifact]
        browser_artifacts._display_recorder_acquisition = dr.DisplayRecorderAcquisition(rec, rec.video_artifact, True)

    monkeypatch.setattr(factory_module, "prepare_local_display_recording", _fake_prepare)
    playwright = MagicMock()
    playwright.chromium.launch_persistent_context = AsyncMock(side_effect=asyncio.CancelledError())

    try:
        with pytest.raises(asyncio.CancelledError):
            await factory_module._create_headful_chromium(playwright, workflow_run_id="wr_t1")
        assert (":99", "wr_t1") not in dr._REGISTRY  # released + deregistered, not orphaned
        assert rec.is_stopped
    finally:
        dr._REGISTRY.pop((":99", "wr_t1"), None)


@pytest.mark.asyncio
@pytest.mark.parametrize("abandon_hook_raises", [False, True], ids=["hook_ok", "hook_raises"])
@pytest.mark.parametrize(
    "release_cancels, post_return_error, expected_exc",
    [
        # ordinary post-return error -> close before release, cleanup runs, error wraps
        (False, RuntimeError("post-return-boom"), Exception),
        # a release cancel: cleanup_func STILL runs once, then cancellation wins
        (True, RuntimeError("post-return-boom"), asyncio.CancelledError),
        # the post-return work itself is cancelled: the same cleanup order, then the cancellation propagates
        (False, asyncio.CancelledError(), asyncio.CancelledError),
    ],
    ids=["ordinary_error", "release_cancel_runs_cleanup", "post_return_cancel"],
)
async def test_factory_closes_context_before_releasing_recorder_on_post_return_failure(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    release_cancels: bool,
    post_return_error: BaseException,
    expected_exc: type[BaseException],
    abandon_hook_raises: bool,
) -> None:
    # A post-return setup failure must unmap the tenant's window (context.close) BEFORE the display fence is
    # released (freeing the fence while mapped lets a later different-owner acquire capture it), and cleanup_func
    # must run exactly once afterward. A CancelledError from the release still runs cleanup_func, then wins.
    order: list[str] = []
    _factory_harness(monkeypatch)

    rec = dr.DisplayRecorder(
        display=":99",
        owner_id="wr_t1",
        process=SimpleNamespace(returncode=0),  # already exited: stop() completes without signalling
        lock_fd=-1,
        video_artifact=VideoArtifact(video_path=str(tmp_path / "r.mp4")),
    )
    dr._REGISTRY[(":99", "wr_t1")] = rec

    fake_context = AsyncMock()

    async def _close() -> None:
        order.append("close")

    fake_context.close = _close
    cleanup = AsyncMock(side_effect=lambda: order.append("cleanup"))

    async def _creator(playwright: Any, **kwargs: Any) -> tuple[Any, BrowserArtifacts, Any]:
        artifacts = BrowserArtifacts()
        artifacts._display_recorder = rec
        artifacts._display_recorder_acquisition = dr.DisplayRecorderAcquisition(rec, rec.video_artifact, True)
        return fake_context, artifacts, cleanup

    BrowserContextFactory.register_type("test-close-before-release", _creator)
    monkeypatch.setattr(factory_module.settings, "BROWSER_TYPE", "test-close-before-release")

    real_release = factory_module.release_display_recorder

    async def _release(recorder: Any) -> None:
        order.append("release")
        await real_release(recorder)  # actually stop + deregister
        if release_cancels:  # finish-then-re-raise: recorder fully released, then the cancel surfaces
            raise asyncio.CancelledError()

    monkeypatch.setattr(factory_module, "release_display_recorder", _release)

    def _boom(*_a: Any, **_k: Any) -> None:
        raise post_return_error

    monkeypatch.setattr(factory_module, "register_playwright_input_context", _boom)

    def _raising_hook(_context: Any) -> None:
        raise RuntimeError("hook-secret-text")

    if abandon_hook_raises:
        # A failing abandonment report never skips the cleanup or replaces the original failure.
        monkeypatch.setattr(factory_module.app.AGENT_FUNCTION, "on_browser_context_abandoned", _raising_hook)

    try:
        with structlog.testing.capture_logs() as logs, pytest.raises(expected_exc):
            await BrowserContextFactory.create_browser_context(playwright=object())
        reports = [entry for entry in logs if entry["event"] == "Failed to report an abandoned browser context"]
        assert [(entry.get("error_type"), "exc_info" in entry) for entry in reports] == (
            [("RuntimeError", False)] if abandon_hook_raises else []
        )
        assert all("hook-secret-text" not in repr(entry) for entry in logs)
        assert order == ["close", "release", "cleanup"]  # unmap -> fence release -> cleanup_func, in that order
        cleanup.assert_awaited_once()  # cleanup_func runs exactly once even when the release cancels
        assert (":99", "wr_t1") not in dr._REGISTRY and rec.is_stopped  # released + deregistered
    finally:
        dr._REGISTRY.pop((":99", "wr_t1"), None)


def _stub_local_launch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> MagicMock:
    monkeypatch.setattr(BrowserContextFactory, "update_chromium_browser_preferences", MagicMock())
    monkeypatch.setattr(
        BrowserContextFactory,
        "build_browser_args",
        MagicMock(return_value={"record_har_path": str(tmp_path / "h.har")}),
    )
    monkeypatch.setattr(factory_module, "initialize_download_dir", lambda: str(tmp_path / "downloads"))
    playwright = MagicMock()
    playwright.chromium.launch_persistent_context = AsyncMock(return_value=MagicMock())
    return playwright


@pytest.mark.asyncio
@pytest.mark.parametrize("creator_name", ["_create_headless_chromium", "_create_headful_chromium"])
async def test_saved_profile_launch_drops_prior_downloads_and_keeps_login_state(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, creator_name: str
) -> None:
    from skyvern.forge import app

    profile = tmp_path / "profile"
    write_profile_with_prior_download(profile)
    monkeypatch.setattr(
        app.STORAGE, "retrieve_browser_profile_snapshot", AsyncMock(return_value=BrowserProfileSnapshot(str(profile)))
    )
    playwright = _stub_local_launch(monkeypatch, tmp_path)

    await getattr(factory_module, creator_name)(playwright, browser_profile_id="bp_test", organization_id="o_test")

    assert history_row_counts(profile) == {"urls": 1, "downloads": 0, "downloads_url_chains": 0, "downloads_slices": 0}
    assert not (profile / "Default" / "shared_proto_db").exists()
    assert (profile / "Default" / "Cookies").read_bytes() == b"synthetic-cookie-jar"


@pytest.mark.asyncio
async def test_fresh_profile_launch_leaves_the_temp_profile_untouched(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from skyvern.forge import app

    fresh = tmp_path / "fresh"
    write_profile_with_prior_download(fresh)
    monkeypatch.setattr(app.STORAGE, "retrieve_browser_profile_snapshot", AsyncMock(return_value=None))
    monkeypatch.setattr(factory_module, "make_run_temp_directory", lambda **_: str(fresh))
    playwright = _stub_local_launch(monkeypatch, tmp_path)

    await factory_module._create_headless_chromium(playwright, browser_profile_id="bp_test", organization_id="o_test")

    assert history_row_counts(fresh)["downloads"] == 1
    assert (fresh / "Default" / "shared_proto_db").exists()


@pytest.mark.asyncio
async def test_saved_profile_with_unreadable_history_still_launches(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from skyvern.forge import app

    profile = tmp_path / "profile"
    write_profile_with_prior_download(profile)
    (profile / "Default" / "History").write_bytes(b"not a sqlite database")
    monkeypatch.setattr(
        app.STORAGE, "retrieve_browser_profile_snapshot", AsyncMock(return_value=BrowserProfileSnapshot(str(profile)))
    )
    playwright = _stub_local_launch(monkeypatch, tmp_path)

    _, artifacts, _ = await factory_module._create_headless_chromium(
        playwright, browser_profile_id="bp_test", organization_id="o_test"
    )

    assert artifacts.applied_browser_profile_id == "bp_test"
    playwright.chromium.launch_persistent_context.assert_awaited_once()
    assert (profile / "Default" / "History").read_bytes() == b"not a sqlite database"
    assert not (profile / "Default" / "shared_proto_db").exists()

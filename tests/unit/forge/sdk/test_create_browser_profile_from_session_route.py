"""Tests for POST /browser_profiles with a browser_session_id (create-from-session + source reap)."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from botocore.exceptions import ClientError
from fastapi import APIRouter, FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr, ValidationError
from sqlalchemy import event
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

import skyvern.forge.sdk.db.repositories.browser_sessions as browser_sessions_repository
from skyvern.config import settings
from skyvern.exceptions import SkyvernHTTPException
from skyvern.forge import app as forge_app
from skyvern.forge.sdk.artifact.storage.base import BrowserProfileSnapshot
from skyvern.forge.sdk.artifact.storage.browser_profile_archive import ProfilePublicationConflict
from skyvern.forge.sdk.artifact.storage.local import LocalStorage
from skyvern.forge.sdk.artifact.storage.s3 import S3Storage
from skyvern.forge.sdk.cache.local import LocalCache
from skyvern.forge.sdk.db.models import BrowserProfileModel
from skyvern.forge.sdk.db.repositories.browser_sessions import BrowserSessionsRepository
from skyvern.forge.sdk.encrypt.files import FILE_MAGIC
from skyvern.forge.sdk.routes import browser_profiles as browser_profiles_route
from skyvern.forge.sdk.schemas.browser_profiles import BrowserProfile, CreateBrowserProfileRequest
from skyvern.forge.sdk.schemas.persistent_browser_sessions import (
    EXTERNAL_CDP_BROWSER_VENDOR,
    PersistentBrowserSession,
)
from skyvern.forge.sdk.services import org_auth_service
from skyvern.forge.sdk.workflow.browser_session_persistence import retrieve_persisted_workflow_browser_snapshot
from skyvern.forge.sdk.workflow.models.workflow import WorkflowRunStatus
from skyvern.forge.sdk.workflow.service import WorkflowService
from skyvern.schemas.runs import ProxyLocation, ProxyLocationInput
from skyvern.webeye.browser_artifacts import BrowserArtifacts
from skyvern.webeye.browser_profile_utils import operator_profile_generation, write_operator_profile_marker
from skyvern.webeye.profile_cookie_merge import SIGNIN_COOKIES_FILENAME
from tests.unit.forge.sdk.artifact.storage.test_helpers import (
    ProfileTransport,
    artifact_root,
    install_s3_profile_transport,
)
from tests.unit.scoped_asyncio import ScopedAsyncio

_default_profile_template_candidates = browser_profiles_route._default_browser_profile_template_candidates


def _session(**kwargs: object) -> PersistentBrowserSession:
    base: dict[str, object] = {
        "persistent_browser_session_id": "pbs_1",
        "organization_id": "org_oss",
        "created_at": datetime(2026, 1, 1),
        "modified_at": datetime(2026, 1, 1),
    }
    base.update(kwargs)
    return PersistentBrowserSession(**base)


def _profile() -> BrowserProfile:
    return BrowserProfile(
        browser_profile_id="bp_new",
        organization_id="org_oss",
        name="my profile",
        created_at=datetime(2026, 1, 1),
        modified_at=datetime(2026, 1, 1),
    )


_stored_rows: list[dict[str, object]] = []


async def _stored_profile(*, workflow_permanent_id: str | None = None, **kwargs: object) -> BrowserProfile:
    _stored_rows.append({"workflow_permanent_id": workflow_permanent_id, **kwargs})
    return _profile().model_copy(update={"workflow_permanent_id": workflow_permanent_id})


@pytest.fixture(autouse=True)
def _restore_forge_app() -> Iterator[None]:
    previous_app = object.__getattribute__(forge_app, "_inst")
    yield
    object.__setattr__(forge_app, "_inst", previous_app)


@pytest.fixture(autouse=True)
def _use_minimal_empty_profile_seed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(browser_profiles_route, "_default_browser_profile_template_candidates", list)


def _build_client(
    monkeypatch: pytest.MonkeyPatch,
    *,
    raise_server_exceptions: bool = False,
) -> tuple[TestClient, SimpleNamespace]:
    _stored_rows.clear()

    async def _fake_org() -> SimpleNamespace:
        return SimpleNamespace(organization_id="org_oss")

    clock = SimpleNamespace(now=0.0)

    async def _sleep(seconds: float) -> None:
        clock.now += seconds
        await asyncio.sleep(0)

    monkeypatch.setattr(browser_profiles_route, "time", SimpleNamespace(monotonic=lambda: clock.now))

    mocks = SimpleNamespace(
        get_session=AsyncMock(),
        get_workflow_run=AsyncMock(),
        get_workflow=AsyncMock(),
        create_profile=AsyncMock(side_effect=_stored_profile),
        stored_rows=_stored_rows,
        session_workflow=AsyncMock(return_value=None),
        session_workflows=AsyncMock(return_value=frozenset()),
        enforce_folder_access_for_ids=AsyncMock(return_value=None),
        get_db_profile=AsyncMock(return_value=SimpleNamespace(is_managed=True, workflow_permanent_id="wp_1")),
        delete_db_profile=AsyncMock(),
        hard_delete_db_profile=AsyncMock(),
        retrieve_profile=AsyncMock(),
        profile_exists=AsyncMock(return_value=False),
        retrieve_session=AsyncMock(),
        store_profile=AsyncMock(),
        delete_profile_blob=AsyncMock(),
        rate_limit_submit_run=AsyncMock(),
        get_workflow_browser_session_storage_key=AsyncMock(return_value="wp_1"),
        engine_enabled=AsyncMock(return_value=True),
        observe_session=AsyncMock(),
        release_observed_session=AsyncMock(),
        saved_at_teardown=Mock(return_value=False),
        sleep=AsyncMock(side_effect=_sleep),
        cache=LocalCache(),
        clock=clock,
    )
    monkeypatch.setattr(browser_profiles_route, "asyncio", ScopedAsyncio(sleep=mocks.sleep))

    async def retrieve_snapshot(**kwargs: str) -> BrowserProfileSnapshot | None:
        directory = await mocks.retrieve_profile(**kwargs)
        return BrowserProfileSnapshot(directory) if isinstance(directory, str) else directory

    async def retrieve_session_snapshot(**kwargs: str) -> BrowserProfileSnapshot | None:
        directory = await mocks.retrieve_session(**kwargs)
        return BrowserProfileSnapshot(directory) if isinstance(directory, str) else directory

    forge_app.set_app(
        SimpleNamespace(
            CACHE=mocks.cache,
            AGENT_FUNCTION=SimpleNamespace(
                is_browser_memory_engine_enabled_for_org=mocks.engine_enabled,
                enforce_folder_access_for_ids=mocks.enforce_folder_access_for_ids,
                browser_session_profile_saved_at_teardown=mocks.saved_at_teardown,
            ),
            RATE_LIMITER=SimpleNamespace(rate_limit_submit_run=mocks.rate_limit_submit_run),
            PERSISTENT_SESSIONS_MANAGER=SimpleNamespace(
                get_observer_browser_state=mocks.observe_session,
                release_observer_browser_state=mocks.release_observed_session,
            ),
            WORKFLOW_SERVICE=SimpleNamespace(
                get_workflow_browser_session_storage_key=mocks.get_workflow_browser_session_storage_key,
            ),
            DATABASE=SimpleNamespace(
                browser_sessions=SimpleNamespace(
                    get_persistent_browser_session=mocks.get_session,
                    get_browser_session_workflow_permanent_id=mocks.session_workflow,
                    get_browser_session_workflow_permanent_ids=mocks.session_workflows,
                    create_browser_profile=mocks.create_profile,
                    get_browser_profile=mocks.get_db_profile,
                    delete_browser_profile=mocks.delete_db_profile,
                    hard_delete_browser_profile=mocks.hard_delete_db_profile,
                ),
                workflow_runs=SimpleNamespace(get_workflow_run=mocks.get_workflow_run),
                workflows=SimpleNamespace(get_workflow=mocks.get_workflow),
            ),
            STORAGE=SimpleNamespace(
                retrieve_browser_profile=mocks.retrieve_profile,
                retrieve_browser_profile_snapshot=retrieve_snapshot,
                browser_profile_exists=mocks.profile_exists,
                retrieve_browser_session_snapshot=retrieve_session_snapshot,
                store_browser_profile=mocks.store_profile,
                delete_browser_profile=mocks.delete_profile_blob,
            ),
        )
    )

    test_router = APIRouter()
    test_router.add_api_route(
        "/browser_profiles",
        browser_profiles_route.create_browser_profile,
        methods=["POST"],
        response_model=BrowserProfile,
    )
    test_router.add_api_route(
        "/browser_profiles/",
        browser_profiles_route.create_browser_profile,
        methods=["POST"],
        response_model=BrowserProfile,
        include_in_schema=False,
    )

    fastapi_app = FastAPI()
    fastapi_app.dependency_overrides[org_auth_service.get_current_org] = _fake_org
    fastapi_app.include_router(test_router, prefix="/v1")

    @fastapi_app.exception_handler(SkyvernHTTPException)
    async def _handle(request: Request, exc: SkyvernHTTPException) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content={"detail": exc.message})

    # raise_server_exceptions=False so an un-mapped error surfaces as a 500 response (as in prod)
    # rather than propagating out of the TestClient — the failed-promote path re-raises after rollback.
    return TestClient(fastapi_app, raise_server_exceptions=raise_server_exceptions), mocks


def test_request_model_rejects_both_sources() -> None:
    with pytest.raises(ValidationError, match="Provide only one of browser_session_id or workflow_run_id"):
        CreateBrowserProfileRequest(name="my profile", browser_session_id="pbs_1", workflow_run_id="wr_1")


def test_whitespace_source_id_returns_422(monkeypatch: pytest.MonkeyPatch) -> None:
    client, mocks = _build_client(monkeypatch)

    response = client.post("/v1/browser_profiles/", json={"name": "fresh profile", "browser_session_id": " "})

    assert response.status_code == 422
    mocks.create_profile.assert_not_awaited()
    mocks.store_profile.assert_not_awaited()


def _make_default_profile_template(
    tmp_path: Path,
    *,
    name: str = "default_profile",
    marker: str = "from-template",
) -> Path:
    template = tmp_path / name
    (template / "Default").mkdir(parents=True)
    (template / "Default" / "Preferences").write_text('{"profile": "template"}', encoding="utf-8")
    (template / "Default" / "template-marker.txt").write_text(marker, encoding="utf-8")
    (template / "Local State").write_text('{"local": "template"}', encoding="utf-8")
    (template / "ShaderCache").mkdir()
    (template / "ShaderCache" / "cache.bin").write_bytes(b"cache")
    return template


def test_create_empty_profile_stores_default_profile_seed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    client, mocks = _build_client(monkeypatch)
    template = _make_default_profile_template(tmp_path)
    captured_directory: dict[str, str] = {}

    async def _store_profile(**kwargs: str) -> None:
        directory = Path(kwargs["directory"])
        captured_directory["path"] = str(directory)
        assert (directory / "Default" / "Preferences").read_text(encoding="utf-8") == '{"profile": "template"}'
        assert (directory / "Default" / "template-marker.txt").read_text(encoding="utf-8") == "from-template"
        assert (directory / "Local State").read_text(encoding="utf-8") == '{"local": "template"}'
        assert not (directory / "ShaderCache").exists()

    monkeypatch.setattr(browser_profiles_route, "_default_browser_profile_template_candidates", lambda: [template])
    mocks.store_profile.side_effect = _store_profile

    response = client.post("/v1/browser_profiles/", json={"name": "fresh profile", "description": "blank"})

    assert response.status_code == 200
    mocks.rate_limit_submit_run.assert_awaited_once_with("org_oss")
    mocks.create_profile.assert_awaited_once_with(
        organization_id="org_oss",
        name="fresh profile",
        description="blank",
        proxy_location=None,
        proxy_session_id=None,
    )
    mocks.store_profile.assert_awaited_once()
    assert captured_directory["path"]
    assert not Path(captured_directory["path"]).exists()
    mocks.delete_db_profile.assert_not_awaited()
    mocks.hard_delete_db_profile.assert_not_awaited()


def test_create_empty_profile_persists_requested_proxy_pin(monkeypatch: pytest.MonkeyPatch) -> None:
    client, mocks = _build_client(monkeypatch)

    response = client.post(
        "/v1/browser_profiles/",
        json={
            "name": "fresh profile",
            "proxy_location": ProxyLocation.RESIDENTIAL_ISP,
            "proxy_session_id": "abc1234567",
        },
    )

    assert response.status_code == 200
    mocks.create_profile.assert_awaited_once_with(
        organization_id="org_oss",
        name="fresh profile",
        description=None,
        proxy_location=ProxyLocation.RESIDENTIAL_ISP,
        proxy_session_id="abc1234567",
    )
    mocks.store_profile.assert_awaited_once()


def test_default_profile_template_candidates_come_from_configured_directory(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    (tmp_path / "chrome").mkdir()
    (tmp_path / "chrome_100").mkdir()
    (tmp_path / "chrome_200").mkdir()
    (tmp_path / "chrome_backup").mkdir()
    (tmp_path / "chromium_150").mkdir()
    (tmp_path / "firefox_999").mkdir()
    monkeypatch.setattr(browser_profiles_route.settings, "DEFAULT_BROWSER_PROFILE_DIR", str(tmp_path))

    assert _default_profile_template_candidates() == [
        tmp_path,
        tmp_path / "chrome_200",
        tmp_path / "chrome_100",
        tmp_path / "chrome",
        tmp_path / "chromium_150",
        tmp_path / "chromium",
    ]


def test_create_empty_profile_uses_latest_versioned_default_profile(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    client, mocks = _build_client(monkeypatch)
    monkeypatch.setattr(browser_profiles_route.settings, "DEFAULT_BROWSER_PROFILE_DIR", str(tmp_path))
    _make_default_profile_template(tmp_path, name="chrome_100", marker="old-template")
    operator_template = _make_default_profile_template(tmp_path, name="chrome", marker="operator-template")
    generation = operator_profile_generation(str(operator_template))
    write_operator_profile_marker(str(tmp_path), "chrome", generation or "")

    async def _store_profile(**kwargs: str) -> None:
        directory = Path(kwargs["directory"])
        assert (directory / "Default" / "template-marker.txt").read_text(encoding="utf-8") == "old-template"

    monkeypatch.setattr(
        browser_profiles_route,
        "_default_browser_profile_template_candidates",
        _default_profile_template_candidates,
    )
    mocks.store_profile.side_effect = _store_profile

    response = client.post("/v1/browser_profiles/", json={"name": "fresh profile"})

    marker_file = operator_template / "Default" / "template-marker.txt"
    marker_file.write_text("repaired-template-with-new-size")

    assert response.status_code == 200
    assert browser_profiles_route._is_valid_browser_profile_template(operator_template)


def test_empty_profile_seed_rejects_template_changed_during_copy(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _make_default_profile_template(tmp_path, name="chrome")
    profile_dir = tmp_path / "seed"
    profile_dir.mkdir()
    copy_template = browser_profiles_route._copy_browser_profile_template

    def _copy_then_change(source: Path, destination: Path) -> None:
        copy_template(source, destination)
        (source / "Default" / "template-marker.txt").write_text("replacement", encoding="utf-8")

    monkeypatch.setattr(browser_profiles_route, "_copy_browser_profile_template", _copy_then_change)
    browser_profiles_route._seed_empty_browser_profile_directory(profile_dir)

    assert (profile_dir / "Default" / "Preferences").read_text(encoding="utf-8") == "{}"
    assert not (profile_dir / "Default" / "template-marker.txt").exists()


def test_create_empty_profile_falls_back_to_minimal_seed(monkeypatch: pytest.MonkeyPatch) -> None:
    client, mocks = _build_client(monkeypatch)
    captured_directory: dict[str, str] = {}

    async def _store_profile(**kwargs: str) -> None:
        directory = Path(kwargs["directory"])
        captured_directory["path"] = str(directory)
        assert (directory / "Default" / "Preferences").read_text(encoding="utf-8") == "{}"
        assert (directory / "Local State").read_text(encoding="utf-8") == "{}"

    monkeypatch.setattr(browser_profiles_route, "_default_browser_profile_template_candidates", list)
    mocks.store_profile.side_effect = _store_profile

    response = client.post("/v1/browser_profiles/", json={"name": "fresh profile"})

    assert response.status_code == 200
    mocks.rate_limit_submit_run.assert_awaited_once_with("org_oss")
    mocks.store_profile.assert_awaited_once()
    assert captured_directory["path"]
    assert not Path(captured_directory["path"]).exists()


def test_create_empty_profile_rate_limit_failure_does_not_seed_or_create(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, mocks = _build_client(monkeypatch)
    create_directory = Mock(side_effect=AssertionError("profile directory should not be created"))
    mocks.rate_limit_submit_run.side_effect = HTTPException(status_code=429, detail="rate limited")
    monkeypatch.setattr(browser_profiles_route, "_create_empty_browser_profile_directory", create_directory)

    response = client.post("/v1/browser_profiles/", json={"name": "fresh profile"})

    assert response.status_code == 429
    create_directory.assert_not_called()
    mocks.create_profile.assert_not_awaited()
    mocks.store_profile.assert_not_awaited()


def _workflow_run(**kwargs: object) -> SimpleNamespace:
    base: dict[str, object] = {
        "workflow_run_id": "wr_1",
        "workflow_id": "w_1",
        "workflow_permanent_id": "wp_1",
        "browser_profile_id": None,
        "browser_sink_profile_id": None,
        "browser_session_id": None,
    }
    base.update(kwargs)
    return SimpleNamespace(**base)


def test_create_from_run_promotes_even_when_persist_flag_off(monkeypatch: pytest.MonkeyPatch) -> None:
    # Browser Memory un-gate: any run with a persisted archive can be promoted, regardless of the
    # legacy persist_browser_session flag. Fails on the old code (gate raised 400 when persist=False).
    client, mocks = _build_client(monkeypatch)
    mocks.get_workflow_run.return_value = _workflow_run()
    mocks.get_workflow.return_value = SimpleNamespace(
        workflow_permanent_id="wp_1",
        persist_browser_session=False,
        workflow_definition=SimpleNamespace(blocks=[], parameters=[]),
    )
    mocks.retrieve_session.return_value = "/tmp/session-dir"

    response = client.post("/v1/browser_profiles", json={"name": "promoted", "workflow_run_id": "wr_1"})

    assert response.status_code == 200
    mocks.store_profile.assert_awaited_once()
    mocks.rate_limit_submit_run.assert_not_awaited()


def test_create_from_run_400_when_no_persisted_archive(monkeypatch: pytest.MonkeyPatch) -> None:
    client, mocks = _build_client(monkeypatch)
    mocks.get_workflow_run.return_value = _workflow_run()
    mocks.get_workflow.return_value = SimpleNamespace(
        workflow_permanent_id="wp_1",
        persist_browser_session=True,
        workflow_definition=SimpleNamespace(blocks=[], parameters=[]),
    )
    mocks.retrieve_session.return_value = None

    response = client.post("/v1/browser_profiles", json={"name": "promoted", "workflow_run_id": "wr_1"})

    assert response.status_code == 400
    mocks.store_profile.assert_not_awaited()


def test_create_empty_profile_does_not_create_db_row_when_blank_directory_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, mocks = _build_client(monkeypatch)

    def _raise_directory_error() -> str:
        raise RuntimeError("temp dir failed")

    monkeypatch.setattr(browser_profiles_route, "_create_empty_browser_profile_directory", _raise_directory_error)

    response = client.post("/v1/browser_profiles/", json={"name": "fresh profile"})

    assert response.status_code == 500
    mocks.create_profile.assert_not_awaited()
    mocks.delete_db_profile.assert_not_awaited()
    mocks.hard_delete_db_profile.assert_not_awaited()
    mocks.store_profile.assert_not_awaited()


@pytest.mark.parametrize("scenario", ["upload-failed", "local-competing-seal", "local-competing-seal-copy-error"])
def test_create_empty_profile_rolls_back_when_archive_store_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, scenario: str
) -> None:
    client, mocks = _build_client(monkeypatch, raise_server_exceptions=scenario != "upload-failed")
    if scenario == "upload-failed":
        mocks.store_profile.side_effect = RuntimeError("s3 upload failed")
        response = client.post("/v1/browser_profiles/", json={"name": "fresh profile"})
        assert response.status_code == 500
        mocks.hard_delete_db_profile.assert_awaited_once_with("bp_new", organization_id="org_oss")
        mocks.delete_db_profile.assert_not_awaited()
        return

    source = _encrypted_session_export_source(monkeypatch, tmp_path)
    durable = tmp_path / "durable"
    monkeypatch.setattr(settings, "BROWSER_SESSION_BASE_PATH", str(durable))
    storage = LocalStorage()
    asyncio.run(storage.store_browser_profile("org_oss", "bp_new", str(source)))
    legacy = durable / "org_oss" / "profiles" / "bp_new"
    sealed = legacy.with_suffix(".zip.enc")
    winner = sealed.read_bytes()
    sealed.unlink()
    monkeypatch.setattr(settings, "SKYVERN_ENCRYPT_BROWSER_PROFILES", False)
    monkeypatch.setattr(object.__getattribute__(forge_app, "_inst"), "STORAGE", storage)

    rows: set[str] = set()

    def create_profile(**_: object) -> BrowserProfile:
        created = _profile()
        rows.add(created.browser_profile_id)
        return created

    def remove_profile(profile_id: str, **_: object) -> None:
        rows.remove(profile_id)

    mocks.create_profile.side_effect = create_profile
    mocks.hard_delete_db_profile.side_effect = remove_profile
    copy = storage._copy_directory_best_effort
    copy_error = OSError("interrupted legacy copy")

    def publish_during_copy(src: Path, dest: Path) -> None:
        sealed.write_bytes(winner)
        copy(src, dest)
        if scenario == "local-competing-seal-copy-error":
            raise copy_error

    with monkeypatch.context() as copying:
        copying.setattr(storage, "_copy_directory_best_effort", publish_during_copy)
        with pytest.raises((OSError, RuntimeError)) as caught:
            client.post("/v1/browser_profiles/", json={"name": "fresh profile"})

    assert rows == {"bp_new"}
    assert not legacy.exists() and sealed.read_bytes() == winner
    restored = asyncio.run(storage.retrieve_browser_profile_snapshot("org_oss", "bp_new"))
    assert restored is not None and restored.encrypted
    assert (Path(restored.directory) / "Default" / "Cookies").read_bytes() == b"synthetic-session-state"
    if scenario == "local-competing-seal-copy-error":
        assert caught.value is copy_error and isinstance(copy_error.__cause__, ProfilePublicationConflict)
    else:
        assert isinstance(caught.value, ProfilePublicationConflict)


@pytest.mark.asyncio
async def test_running_session_profile_dates_a_taken_name_instead_of_overwriting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _client, mocks = _build_client(monkeypatch)
    mocks.get_session.return_value = _session()
    mocks.observe_session.return_value = _running_browser(
        [{"name": "sid", "value": "1", "domain": "portal.example.com", "path": "/"}],
        page_url="https://portal.example.com/members",
    )
    duplicate = IntegrityError("insert", {}, Exception("duplicate"))
    mocks.create_profile.side_effect = [duplicate, duplicate, _profile()]

    profile, _count = await browser_profiles_route.create_profile_from_running_session(
        organization_id="org_oss",
        browser_session_id="pbs_1",
        login_urls=["https://portal.example.com/login"],
        name="Sign-in for portal.example.com",
        description=None,
    )

    assert profile == _profile()
    names = [call.kwargs["name"] for call in mocks.create_profile.await_args_list]
    stamp = r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}"
    assert names[0] == "Sign-in for portal.example.com"
    assert re.fullmatch(rf"Sign-in for portal\.example\.com \({stamp}\)", names[1])
    assert re.fullmatch(rf"Sign-in for portal\.example\.com \({stamp} [0-9a-f]{{4}}\)", names[2])
    mocks.store_profile.assert_awaited_once()


@pytest.mark.asyncio
async def test_create_empty_profile_rolls_back_when_a_timeout_cancels_the_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, mocks = _build_client(monkeypatch)
    mocks.store_profile.side_effect = asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await browser_profiles_route._create_empty_profile(organization_id="org_oss", name="n", description=None)

    mocks.hard_delete_db_profile.assert_awaited_once_with("bp_new", organization_id="org_oss")


def test_create_empty_profile_preserves_store_error_when_rollback_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    client, mocks = _build_client(monkeypatch, raise_server_exceptions=True)
    mocks.store_profile.side_effect = RuntimeError("s3 upload failed")
    mocks.hard_delete_db_profile.side_effect = RuntimeError("db rollback failed")

    with pytest.raises(RuntimeError, match="s3 upload failed"):
        client.post("/v1/browser_profiles/", json={"name": "fresh profile"})

    mocks.hard_delete_db_profile.assert_awaited_once_with("bp_new", organization_id="org_oss")
    mocks.delete_db_profile.assert_not_awaited()


def test_create_empty_profile_preserves_duplicate_name_handling(monkeypatch: pytest.MonkeyPatch) -> None:
    client, mocks = _build_client(monkeypatch)
    mocks.create_profile.side_effect = IntegrityError("insert", {}, Exception("duplicate"))

    response = client.post("/v1/browser_profiles/", json={"name": "my profile"})

    assert response.status_code == 409
    assert "already exists" in response.json()["detail"]
    mocks.store_profile.assert_not_awaited()


async def _promote_persisted_workflow_archive(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, sqlite_engine: AsyncEngine, mode: str
) -> None:
    client, mocks = _build_client(monkeypatch)
    forge = object.__getattribute__(forge_app, "_inst")
    repository = BrowserSessionsRepository(async_sessionmaker(sqlite_engine, expire_on_commit=False))
    service = WorkflowService()
    session = _encrypted_session_export_source(monkeypatch, tmp_path)
    source = tmp_path / "temp" / "session"
    source.parent.mkdir()
    session.rename(source)
    transport = ProfileTransport()
    storage: S3Storage | LocalStorage
    if mode in {"sealed-local", "plain-local"}:
        monkeypatch.setattr(settings, "BROWSER_SESSION_BASE_PATH", str(tmp_path / "durable"))
        storage = LocalStorage(artifact_path=str(tmp_path / "artifacts"))
    else:
        monkeypatch.setattr(settings, "AWS_S3_BUCKET_BROWSER_SESSIONS", "fixture-profiles")
        storage = S3Storage(bucket="fixture-profiles")
        install_s3_profile_transport(storage, transport, monkeypatch)
    post_stat_failure = mode in {
        "upload-unconfirmed",
        "post-stat-competing",
        "post-stat-forbidden",
        "upload-cancelled-conflict",
    }
    encrypted = not post_stat_failure and mode not in {"plain-local", "closed-edge-plaintext"}
    monkeypatch.setattr(settings, "SKYVERN_ENCRYPT_BROWSER_PROFILES", encrypted)
    forge.DATABASE.browser_sessions = repository
    forge.STORAGE = storage
    forge.WORKFLOW_SERVICE = service
    forge.AGENT_FUNCTION.bank_credential_profile_on_healthy_run = AsyncMock()
    forge.AGENT_FUNCTION.hidden_workflow_permanent_ids = AsyncMock(return_value=None)
    forge.AGENT_FUNCTION.should_skip_debug_profile_writeback = AsyncMock(return_value=False)
    forge.AGENT_FUNCTION.persist_external_browser_profile = AsyncMock(return_value=False)
    engine_run = mode in {"closed-stealth", "unmarked-managed"}
    memory_engine = forge.AGENT_FUNCTION.is_browser_memory_engine_enabled = AsyncMock(return_value=engine_run)
    workflow = SimpleNamespace(
        workflow_permanent_id="wp_1",
        persist_browser_session=True,
        workflow_definition=SimpleNamespace(blocks=[], parameters=[]),
        browser_profile_key="fixture",
        browser_profile_id=None,
    )
    run = _workflow_run(
        organization_id="org_oss",
        browser_type="chrome",
        status=WorkflowRunStatus.completed,
        start_fresh_browser=False,
        browser_session_id="pbs_attached" if mode == "attached" else None,
    )
    mocks.get_workflow.return_value = workflow
    mocks.get_workflow_run.return_value = run
    forge.DATABASE.workflow_runs.get_workflow_run_parameters = AsyncMock(return_value=[])
    storage_key = await service.get_workflow_browser_session_storage_key(workflow=workflow, workflow_run=run)
    expected_payload = b"synthetic-session-state"
    expected_writer: str | None = "msedge"
    org = run.organization_id
    artifacts = BrowserArtifacts(browser_session_dir=str(source))
    artifacts._credential_profile_writer = "msedge"
    if mode == "closed-chrome":
        artifacts._credential_profile_writer = expected_writer = "chrome"
    elif engine_run:
        artifacts._credential_profile_writer = expected_writer = "stealth-chromium"
    elif mode in {"attached", "channel-less", "old-worker", "plain-local"}:
        expected_writer = None
        if mode == "channel-less":
            artifacts._credential_profile_writer = None

    if mode in {"closed-chrome", "closed-stealth", "unmarked-managed", "seed-copy"}:
        async with repository.Session() as db:
            db.add(
                BrowserProfileModel(
                    browser_profile_id="bp_managed",
                    organization_id=org,
                    name="Managed source",
                    is_managed=True,
                    workflow_permanent_id="wp_1",
                    source_browser_type="msedge",
                )
            )
            await db.commit()
        if mode != "seed-copy":
            run.browser_profile_id = "bp_managed"
            run.browser_sink_profile_id = "bp_sink"
            run.browser_seed_source = None
            artifacts.applied_browser_profile_id = "bp_managed"
        decoy = tmp_path / "decoy"
        (decoy / "Default").mkdir(parents=True)
        (decoy / "Default" / "Cookies").write_bytes(b"distinct fallback")
        await storage.store_browser_session(org, storage_key, str(decoy), source_browser_type="chrome")
        if mode == "closed-chrome":
            await storage.store_browser_profile(org, "bp_sink", str(decoy), source_browser_type="msedge")

    async def persist_workflow_capture() -> None:
        await service._persist_workflow_browser_session_if_needed(
            workflow, run, SimpleNamespace(browser_artifacts=artifacts), close_browser_on_completion=True
        )

    await persist_workflow_capture()
    if mode in {"closed-chrome", "unmarked-managed"}:
        memory_engine.return_value = True
    if mode == "unmarked-managed":
        expected_payload = b"unmarked managed payload"
        expected_writer = None
        (decoy / "Default" / "Cookies").write_bytes(expected_payload)
        await storage.store_browser_profile(org, "bp_managed", str(decoy))
    elif mode == "seed-copy":
        assert await service._seed_managed_browser_profile_from_legacy_session(
            workflow=workflow, organization_id=org, rendered_key="fixture", browser_profile_id="bp_managed"
        )
        run.browser_profile_id = "bp_managed"
        await storage.store_browser_session(org, storage_key, str(decoy), source_browser_type="chrome")
    elif mode == "old-worker":
        extracted = await storage.retrieve_browser_session(org, storage_key)
        assert extracted is not None
        await storage.store_browser_session(org, storage_key, extracted)
    elif mode == "failed-overwrite":
        original = dict(transport.objects)
        transport.error = OSError("fixture upload failed")
        artifacts._credential_profile_writer = "chrome"
        (source / "Default" / "Cookies").write_bytes(b"failed source generation")
        with pytest.raises(OSError):
            await persist_workflow_capture()
        transport.error = None
        assert transport.objects == original

    monkeypatch.setattr(settings, "SKYVERN_ENCRYPT_BROWSER_PROFILES", False)
    request = {"name": "promoted", "workflow_run_id": "wr_1", "proxy_session_id": "fixture-pin"}
    original = dict(transport.objects)
    uploads_before = len(transport.paths)
    cancelled = mode.startswith("upload-cancelled")
    absent_after_failure = mode in {"upload-failed", "upload-cancelled-before-put"}
    delete_uris: list[str] = []
    original_delete = transport.delete_file

    async def record_delete(uri: str) -> None:
        delete_uris.append(uri)
        await original_delete(uri)

    monkeypatch.setattr(transport, "delete_file", record_delete)
    confirmation_started = asyncio.Event()
    confirmation_released = asyncio.Event()
    competing_seal = b"competing sealed bytes"
    if absent_after_failure or mode == "upload-probe-unreadable":
        transport.error = OSError("fixture upload failed")
        if mode == "upload-probe-unreadable":
            original_stat = transport.get_object_info

            async def unreadable_after_put_attempt(uri: str) -> dict | None:
                if "/profiles/" in uri and len(transport.paths) > uploads_before:
                    raise ClientError({"Error": {"Code": "AccessDenied"}}, "HeadObject")
                return await original_stat(uri)

            monkeypatch.setattr(transport, "get_object_info", unreadable_after_put_attempt)
    elif mode == "upload-failed-present":
        original_upload = transport.upload_file_from_path

        async def upload_then_fail(uri: str, file_path: str, **policy: object) -> None:
            await original_upload(uri, file_path, **policy)
            raise OSError("fixture PUT acknowledgement lost")

        monkeypatch.setattr(transport, "upload_file_from_path", upload_then_fail)
    elif post_stat_failure:
        original_stat = transport.get_object_info

        async def post_upload_stat(uri: str) -> dict | None:
            if not (uri.endswith(".zip.enc") and "/profiles/" in uri and uri.removesuffix(".enc") in transport.objects):
                return await original_stat(uri)
            confirmation_started.set()
            if mode == "upload-cancelled-conflict":
                await confirmation_released.wait()
            if mode in {"post-stat-competing", "post-stat-forbidden"}:
                transport.objects[uri] = competing_seal
                if mode == "post-stat-forbidden":
                    raise ClientError({"Error": {"Code": "AccessDenied"}}, "HeadObject")
                return await original_stat(uri)
            raise TimeoutError("fixture seal confirmation failed")

        monkeypatch.setattr(transport, "get_object_info", post_upload_stat)
    elif mode in {"duplicate", "duplicate-id"}:
        if mode == "duplicate-id":
            existing_profile = await repository.create_browser_profile(
                org, name="Different name", browser_profile_id="bp_collision"
            )
            assert isinstance(storage, S3Storage)
            _, occupied_seal = storage._profile_uris(org, existing_profile.browser_profile_id)
            transport.objects[occupied_seal] = original[occupied_seal] = b"existing sealed bytes"
            monkeypatch.setattr(browser_sessions_repository, "generate_browser_profile_id", lambda: "bp_collision")
            monkeypatch.setattr(
                browser_profiles_route, "generate_browser_profile_id", lambda: "bp_collision", raising=False
            )
        else:
            existing_profile = await repository.create_browser_profile(org, name=request["name"])
    elif mode == "writer-update-failed":

        @event.listens_for(sqlite_engine.sync_engine, "before_cursor_execute")
        def fail_writer_update(conn, cursor, statement, parameters, context, executemany) -> None:
            if statement.startswith("UPDATE browser_profiles SET source_browser_type="):
                raise ConnectionError("fixture writer UPDATE failed")
    elif mode in {"initial-commit-uncertain", "commit-uncertain"}:
        commits = 0
        failing_commit = 1 if mode == "initial-commit-uncertain" else 2

        class CommitThenDisconnectSession(AsyncSession):
            async def commit(self) -> None:
                nonlocal commits
                await super().commit()
                commits += 1
                if commits == failing_commit:
                    raise ConnectionError("fixture lost the database response")

        repository.Session = async_sessionmaker(
            sqlite_engine, class_=CommitThenDisconnectSession, expire_on_commit=False
        )

    if mode == "upload-unconfirmed":
        forge.AGENT_FUNCTION.browser_profile_source_rules_apply = AsyncMock(return_value=True)
        forge.AGENT_FUNCTION.hidden_browser_profile_ids = AsyncMock(return_value=set())
        forge.AGENT_FUNCTION.credential_folders_restricted = AsyncMock(return_value=False)
        client.app.add_api_route("/v1/browser_profiles", browser_profiles_route.list_browser_profiles, methods=["GET"])
        client.app.add_api_route(
            "/v1/browser_profiles/{profile_id}",
            browser_profiles_route.delete_browser_profile,
            methods=["DELETE"],
            status_code=204,
        )

    publication_failed = (
        cancelled or post_stat_failure or mode in {"upload-failed", "upload-probe-unreadable", "upload-failed-present"}
    )
    async with AsyncClient(
        transport=ASGITransport(app=client.app, raise_app_exceptions=False), base_url="http://test"
    ) as api:
        if mode in {"closed-edge-plaintext", "deleted-during-upload"}:
            transport.upload_started.clear()
            transport.pause_upload = True
            promotion = asyncio.create_task(api.post("/v1/browser_profiles", json=request))
            duplicate = None
            try:
                await asyncio.wait_for(transport.upload_started.wait(), 5)
                assert sqlite_engine.pool.checkedout() == 0
                (visible,) = await repository.list_browser_profiles(organization_id=org, managed=False)
                assert visible.name == request["name"] and visible.source_browser_type is None
                assert await repository.get_browser_profile_sources(
                    organization_id=org, browser_profile_ids={visible.browser_profile_id}
                ) == {visible.browser_profile_id: (run.browser_session_id, run.workflow_run_id)}
                if mode == "deleted-during-upload":
                    await repository.delete_browser_profile(visible.browser_profile_id, organization_id=org)
                else:
                    duplicate = asyncio.create_task(api.post("/v1/browser_profiles", json=request))
                    done, _pending = await asyncio.wait({duplicate}, timeout=2)
                    assert done and duplicate.result().status_code == 409
                assert len(transport.paths) == uploads_before + 1
                assert not promotion.done()
            finally:
                transport.upload_released.set()
                response = await promotion
                if duplicate is not None:
                    await duplicate
        elif cancelled:
            transport.upload_started.clear()
            transport.pause_upload = not post_stat_failure
            reached_storage = confirmation_started if post_stat_failure else transport.upload_started
            promotion = asyncio.create_task(api.post("/v1/browser_profiles", json=request))
            try:
                await asyncio.wait_for(reached_storage.wait(), 5)
            finally:
                promotion.cancel()
                await asyncio.sleep(0)
                transport.upload_released.set()
                confirmation_released.set()
                with pytest.raises(asyncio.CancelledError) as error:
                    await promotion
                if post_stat_failure:
                    assert isinstance(error.value.__cause__, ProfilePublicationConflict)
        else:
            response = await api.post("/v1/browser_profiles", json=request)
            if publication_failed:
                assert response.status_code == 500

        if absent_after_failure:
            assert transport.objects == original
            assert delete_uris == []
            assert not await repository.list_browser_profiles(organization_id=org, managed=False)
            transport.error = None
            response = await api.post("/v1/browser_profiles", json=request)
            publication_failed = False

        if publication_failed:
            (retained,) = await repository.list_browser_profiles(organization_id=org, managed=False)
            assert retained.name == request["name"] and retained.source_browser_type is None
            assert await repository.get_browser_profile_sources(
                organization_id=org, browser_profile_ids={retained.browser_profile_id}
            ) == {retained.browser_profile_id: (run.browser_session_id, run.workflow_run_id)}
            assert all(transport.objects.get(uri) == contents for uri, contents in original.items())
            destination = {uri: body for uri, body in transport.objects.items() if uri not in original}
            if mode == "upload-probe-unreadable":
                assert not destination
                assert delete_uris == []
                return
            assert isinstance(storage, S3Storage)
            plain_uri, sealed_uri = storage._profile_uris(org, retained.browser_profile_id)
            if mode in {"post-stat-competing", "post-stat-forbidden"}:
                assert destination[sealed_uri] == competing_seal
                if mode == "post-stat-competing":
                    assert set(destination) == {sealed_uri}
                    return
                assert set(destination) == {plain_uri, sealed_uri}
                return
            assert set(destination) == {sealed_uri if encrypted else plain_uri}
            if mode == "upload-failed-present":
                assert delete_uris == []
            restored = await storage.retrieve_browser_profile_snapshot(org, retained.browser_profile_id)
            assert restored is not None and restored.encrypted is encrypted
            assert (Path(restored.directory) / "Default" / "Cookies").read_bytes() == expected_payload
            if mode == "upload-unconfirmed":
                listed = await api.get("/v1/browser_profiles")
                assert listed.status_code == 200
                assert [BrowserProfile.model_validate(item) for item in listed.json()] == [retained]
                uploads_before_retry = len(transport.paths)
                retry = await api.post("/v1/browser_profiles", json=request)
                assert retry.status_code == 409
                assert len(transport.paths) == uploads_before_retry
                deleted = await api.delete(f"/v1/browser_profiles/{retained.browser_profile_id}")
                assert deleted.status_code == 204
                assert not await repository.list_browser_profiles(organization_id=org, managed=False)
                assert transport.objects == original
            return

    if mode == "deleted-during-upload":
        assert response.status_code == 404
        assert await repository.get_browser_profile(visible.browser_profile_id, organization_id=org) is None
        return
    if mode in {"duplicate", "duplicate-id"}:
        assert response.status_code == 409
        assert await repository.list_browser_profiles(organization_id=org, managed=False) == [existing_profile]
        assert transport.objects == original
        assert len(transport.paths) == uploads_before
        return
    if mode in {"initial-commit-uncertain", "commit-uncertain", "writer-update-failed"}:
        assert response.status_code == 500
        (profile,) = await repository.list_browser_profiles(organization_id=org, managed=False)
        if mode == "initial-commit-uncertain":
            assert commits == 1
            assert profile.source_browser_type is None
            assert transport.objects == original
            assert len(transport.paths) == uploads_before
            return
        if mode == "commit-uncertain":
            assert commits == 2
    else:
        assert response.status_code == 200, response.text
        profile = BrowserProfile.model_validate(response.json())
    persisted = await repository.get_browser_profile(profile.browser_profile_id, organization_id=org)
    assert persisted is not None
    assert persisted == profile
    assert persisted.workflow_permanent_id == "wp_1" and persisted.is_managed is False
    assert persisted.proxy_session_id == "fixture-pin"
    assert await repository.get_browser_profile_sources(
        organization_id=org, browser_profile_ids={profile.browser_profile_id}
    ) == {profile.browser_profile_id: (run.browser_session_id, run.workflow_run_id)}
    restored = await storage.retrieve_browser_profile_snapshot(org, profile.browser_profile_id)
    assert restored is not None and restored.encrypted is encrypted
    assert (Path(restored.directory) / "Default" / "Cookies").read_bytes() == expected_payload
    assert restored.source_browser_type == expected_writer
    assert persisted.source_browser_type == (None if mode == "writer-update-failed" else expected_writer)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode",
    [
        "legacy-call",
        "legacy-session-accessible",
        "legacy-session-denied",
        "closed-edge",
        "closed-edge-plaintext",
        "deleted-during-upload",
        "closed-chrome",
        "closed-stealth",
        "attached",
        "channel-less",
        "old-worker",
        "unmarked-managed",
        "seed-copy",
        "failed-overwrite",
        "upload-failed",
        "upload-failed-present",
        "upload-probe-unreadable",
        "upload-cancelled",
        "upload-cancelled-before-put",
        "upload-cancelled-conflict",
        "upload-unconfirmed",
        "post-stat-competing",
        "post-stat-forbidden",
        "duplicate",
        "duplicate-id",
        "initial-commit-uncertain",
        "commit-uncertain",
        "writer-update-failed",
        "sealed-local",
        "plain-local",
    ],
)
async def test_create_profile_from_workflow_run_still_stores_workflow_archive(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    sqlite_engine: AsyncEngine,
    mode: str,
) -> None:
    if not mode.startswith("legacy-"):
        await _promote_persisted_workflow_archive(monkeypatch, tmp_path, sqlite_engine, mode)
        return
    _client, mocks = _build_client(monkeypatch)
    run_session_id = None if mode == "legacy-call" else "pbs_run"
    saver_may_access_session = mode != "legacy-session-denied"

    async def create_legacy_profile(
        *,
        organization_id: str,
        name: str,
        description: str | None,
        proxy_location: ProxyLocationInput,
        proxy_session_id: str | None,
        workflow_permanent_id: str,
        source_browser_session_id: str | None,
        source_workflow_run_id: str,
    ) -> BrowserProfile:
        return await _stored_profile(
            organization_id=organization_id,
            name=name,
            description=description,
            proxy_location=proxy_location,
            proxy_session_id=proxy_session_id,
            workflow_permanent_id=workflow_permanent_id,
            source_browser_session_id=source_browser_session_id,
            source_workflow_run_id=source_workflow_run_id,
        )

    mocks.create_profile.side_effect = create_legacy_profile
    if not saver_may_access_session:
        mocks.enforce_folder_access_for_ids.side_effect = HTTPException(status_code=403, detail="denied")
    mocks.get_workflow_run.return_value = SimpleNamespace(
        workflow_id="wf_1",
        workflow_permanent_id="wp_1",
        browser_profile_id=None,
        browser_sink_profile_id=None,
        browser_session_id=run_session_id,
    )
    mocks.get_workflow.return_value = SimpleNamespace(
        workflow_permanent_id="wp_1",
        persist_browser_session=True,
        workflow_definition=SimpleNamespace(blocks=[], parameters=[]),
    )
    mocks.retrieve_session.return_value = "/tmp/workflow_session_dir"

    if not saver_may_access_session:
        # The run's browser session may hold other workflows' state, so the saver needs access to that session.
        with pytest.raises(HTTPException) as exc_info:
            await browser_profiles_route._create_profile_from_workflow_run(
                organization_id="org_oss", name="my profile", description=None, workflow_run_id="wr_1"
            )
        assert exc_info.value.status_code == 403
        assert mocks.stored_rows == []
        return
    profile = await browser_profiles_route._create_profile_from_workflow_run(
        organization_id="org_oss",
        name="my profile",
        description=None,
        workflow_run_id="wr_1",
    )

    assert profile.workflow_permanent_id == "wp_1"
    assert mocks.stored_rows[-1]["source_workflow_run_id"] == "wr_1"
    assert mocks.stored_rows[-1]["source_browser_session_id"] == run_session_id
    assert profile.is_managed is False
    mocks.retrieve_session.assert_awaited_once_with(
        organization_id="org_oss",
        workflow_permanent_id="wp_1",
    )
    mocks.store_profile.assert_awaited_once_with(
        organization_id="org_oss",
        profile_id="bp_new",
        directory="/tmp/workflow_session_dir",
        require_encryption=False,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("store_fails", [False, True])
async def test_create_profile_from_workflow_run_discards_the_retrieved_copy_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, store_fails: bool
) -> None:
    temp_root = tmp_path / "temp"
    retrieved_copy = temp_root / "skyvern_browser_profile_x"
    retrieved_copy.mkdir(parents=True)
    (retrieved_copy / "Cookies").write_text("session_token=abc")
    stored_dir = tmp_path / "browser_sessions" / "org_oss" / "wp_1"
    stored_dir.mkdir(parents=True)
    monkeypatch.setattr(browser_profiles_route.settings, "TEMP_PATH", str(temp_root))
    _client, mocks = _build_client(monkeypatch)
    mocks.get_workflow.return_value = SimpleNamespace(
        workflow_permanent_id="wp_1",
        persist_browser_session=True,
        workflow_definition=SimpleNamespace(blocks=[], parameters=[]),
    )
    if store_fails:
        mocks.store_profile.side_effect = RuntimeError("upload failed")

    for source_dir in (retrieved_copy, stored_dir):
        mocks.get_workflow_run.return_value = _workflow_run(
            browser_profile_id="bp_managed" if source_dir == retrieved_copy else None
        )
        mocks.retrieve_profile.return_value = str(retrieved_copy)
        mocks.retrieve_session.return_value = str(stored_dir)
        if store_fails:
            with pytest.raises(RuntimeError):
                await browser_profiles_route._create_profile_from_workflow_run(
                    organization_id="org_oss", name="my profile", description=None, workflow_run_id="wr_1"
                )
        else:
            await browser_profiles_route._create_profile_from_workflow_run(
                organization_id="org_oss", name="my profile", description=None, workflow_run_id="wr_1"
            )

    assert not retrieved_copy.exists()
    assert stored_dir.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("encrypted", [False, True])
async def test_create_profile_from_workflow_run_reads_managed_profile_blob(
    monkeypatch: pytest.MonkeyPatch,
    encrypted: bool,
) -> None:
    _client, mocks = _build_client(monkeypatch)
    mocks.get_workflow_run.return_value = SimpleNamespace(
        workflow_id="wf_1",
        workflow_permanent_id="wp_1",
        browser_profile_id="bp_managed",
        browser_sink_profile_id=None,
        browser_session_id=None,
    )
    mocks.get_workflow.return_value = SimpleNamespace(
        workflow_permanent_id="wp_1",
        persist_browser_session=True,
        workflow_definition=SimpleNamespace(blocks=[], parameters=[]),
    )
    mocks.retrieve_profile.return_value = BrowserProfileSnapshot("/tmp/managed_profile_dir", encrypted)

    profile = await browser_profiles_route._create_profile_from_workflow_run(
        organization_id="org_oss",
        name="my profile",
        description=None,
        workflow_run_id="wr_1",
    )

    assert profile == _profile().model_copy(update={"workflow_permanent_id": "wp_1"})
    mocks.retrieve_profile.assert_awaited_once_with(organization_id="org_oss", profile_id="bp_managed")
    mocks.retrieve_session.assert_not_awaited()
    mocks.store_profile.assert_awaited_once_with(
        organization_id="org_oss",
        profile_id="bp_new",
        directory="/tmp/managed_profile_dir",
        require_encryption=encrypted,
    )


@pytest.mark.asyncio
async def test_create_profile_from_workflow_run_falls_back_to_legacy_archive_for_managed_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _client, mocks = _build_client(monkeypatch)
    mocks.get_workflow_run.return_value = SimpleNamespace(
        workflow_id="wf_1",
        workflow_permanent_id="wp_1",
        browser_profile_id="bp_managed",
        browser_sink_profile_id=None,
        browser_session_id=None,
    )
    mocks.get_workflow.return_value = SimpleNamespace(
        workflow_permanent_id="wp_1",
        persist_browser_session=True,
        workflow_definition=SimpleNamespace(blocks=[], parameters=[]),
    )
    mocks.retrieve_profile.return_value = None
    mocks.retrieve_session.return_value = "/tmp/workflow_session_dir"

    await browser_profiles_route._create_profile_from_workflow_run(
        organization_id="org_oss",
        name="my profile",
        description=None,
        workflow_run_id="wr_1",
    )

    mocks.retrieve_profile.assert_awaited_once_with(organization_id="org_oss", profile_id="bp_managed")
    mocks.retrieve_session.assert_awaited_once_with(
        organization_id="org_oss",
        workflow_permanent_id="wp_1",
    )
    mocks.store_profile.assert_awaited_once_with(
        organization_id="org_oss",
        profile_id="bp_new",
        directory="/tmp/workflow_session_dir",
        require_encryption=False,
    )


@pytest.mark.asyncio
async def test_create_profile_from_workflow_run_skips_user_profile_blob(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _client, mocks = _build_client(monkeypatch)
    mocks.get_workflow_run.return_value = SimpleNamespace(
        workflow_id="wf_1",
        workflow_permanent_id="wp_1",
        browser_profile_id="bp_user",
        browser_sink_profile_id=None,
        browser_session_id=None,
    )
    mocks.get_workflow.return_value = SimpleNamespace(
        workflow_permanent_id="wp_1",
        persist_browser_session=True,
        workflow_definition=SimpleNamespace(blocks=[], parameters=[]),
    )
    mocks.get_db_profile.return_value = SimpleNamespace(is_managed=False)
    mocks.retrieve_session.return_value = "/tmp/workflow_session_dir"

    await browser_profiles_route._create_profile_from_workflow_run(
        organization_id="org_oss",
        name="my profile",
        description=None,
        workflow_run_id="wr_1",
    )

    # A user profile's blob is its curated start state, not the run's end state.
    mocks.retrieve_profile.assert_not_awaited()
    mocks.retrieve_session.assert_awaited_once_with(
        organization_id="org_oss",
        workflow_permanent_id="wp_1",
    )


@pytest.mark.asyncio
async def test_failed_workflow_run_profile_creation_hard_deletes_half_created_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _client, mocks = _build_client(monkeypatch)
    mocks.get_workflow_run.return_value = SimpleNamespace(
        workflow_id="wf_1",
        workflow_permanent_id="wp_1",
        browser_profile_id=None,
        browser_sink_profile_id=None,
        browser_session_id=None,
    )
    mocks.get_workflow.return_value = SimpleNamespace(
        workflow_permanent_id="wp_1",
        persist_browser_session=True,
        workflow_definition=SimpleNamespace(blocks=[], parameters=[]),
    )
    mocks.retrieve_session.return_value = "/tmp/workflow_session_dir"
    mocks.store_profile.side_effect = RuntimeError("s3 upload failed")

    with pytest.raises(RuntimeError, match="s3 upload failed"):
        await browser_profiles_route._create_profile_from_workflow_run(
            organization_id="org_oss",
            name="my profile",
            description=None,
            workflow_run_id="wr_1",
        )

    mocks.hard_delete_db_profile.assert_awaited_once_with("bp_new", organization_id="org_oss")
    mocks.delete_db_profile.assert_not_awaited()


@pytest.mark.parametrize("encrypted", [False, True], ids=["legacy", "encrypted-writes-disabled"])
def test_promote_deletes_source_session_blob(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, encrypted: bool) -> None:
    client, mocks = _build_client(monkeypatch)
    mocks.get_session.return_value = _session(generate_browser_profile=True)
    if encrypted:
        storage, source = _seed_encrypted_session_export(monkeypatch, tmp_path)
        response = client.post("/v1/browser_profiles/", json={"name": "my profile", "browser_session_id": "pbs_1"})
        assert response.status_code == 200, response.text
        assert not source.exists()
        (destination,) = source.parent.iterdir()
        assert destination.name == "bp_new.zip.enc" and destination.read_bytes().startswith(FILE_MAGIC)
        assert not (destination.parent / "bp_new").exists()
        restored = asyncio.run(storage.retrieve_browser_profile("org_oss", "bp_new"))
        assert restored is not None
        assert (Path(restored) / "Default" / "Cookies").read_bytes() == b"synthetic-session-state"
        return
    mocks.retrieve_profile.return_value = "/tmp/session_dir"

    response = client.post("/v1/browser_profiles/", json={"name": "my profile", "browser_session_id": "pbs_1"})

    assert response.status_code == 200
    mocks.rate_limit_submit_run.assert_not_awaited()
    mocks.store_profile.assert_awaited_once()
    mocks.delete_profile_blob.assert_awaited_once_with(organization_id="org_oss", profile_id="pbs_1")


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["route", "running_session"])
async def test_no_profile_is_saved_from_a_registered_external_session(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    client, mocks = _build_client(monkeypatch)
    mocks.get_session.return_value = _session(browser_vendor=EXTERNAL_CDP_BROWSER_VENDOR, generate_browser_profile=True)
    mocks.retrieve_profile.return_value = "/tmp/session_dir"

    if path == "route":
        response = await asyncio.to_thread(
            client.post, "/v1/browser_profiles/", json={"name": "my profile", "browser_session_id": "pbs_1"}
        )
        assert response.status_code == 409
    else:
        with pytest.raises(HTTPException) as raised:
            await browser_profiles_route.create_profile_from_running_session(
                organization_id="org_oss",
                browser_session_id="pbs_1",
                login_urls=["https://portal.example.com/login"],
                name="Sign-in for portal.example.com",
                description=None,
            )
        assert raised.value.status_code == 409

    mocks.create_profile.assert_not_awaited()
    mocks.store_profile.assert_not_awaited()
    mocks.observe_session.assert_not_awaited()


@pytest.mark.parametrize("source_workflows", [frozenset({"wp_1"}), frozenset({"wp_1", "wp_2"})], ids=["one", "several"])
def test_promote_inherits_session_proxy_pin_and_source_workflow(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, source_workflows: frozenset[str]
) -> None:
    client, mocks = _build_client(monkeypatch)
    # The session reaches its workflow only through a link the run lookup does not cover (a debug session).
    mocks.session_workflows.return_value = source_workflows
    monkeypatch.setattr(browser_profiles_route.settings, "TEMP_PATH", str(tmp_path))
    downloads: list[Path] = []

    async def download(**_kwargs: object) -> str:
        directory = tmp_path / f"skyvern_browser_profile_{len(downloads)}"
        directory.mkdir()
        (directory / "Cookies").write_text("session_token=abc")
        downloads.append(directory)
        return str(directory)

    mocks.retrieve_profile.side_effect = download
    mocks.get_session.return_value = _session(
        generate_browser_profile=True,
        proxy_location=ProxyLocation.RESIDENTIAL_ISP,
        proxy_session_id="abc1234567",
    )
    mocks.retrieve_profile.return_value = "/tmp/session_dir"

    response = client.post("/v1/browser_profiles/", json={"name": "my profile", "browser_session_id": "pbs_1"})

    if len(source_workflows) > 1:
        # A session used by several workflows is refused; nothing is stored and no downloaded copy is left behind.
        assert response.status_code == 409
        assert mocks.stored_rows == []
        assert not any(directory.exists() for directory in downloads)
        return
    assert response.status_code == 200
    assert response.json()["workflow_permanent_id"] == "wp_1"
    assert mocks.stored_rows[-1]["source_browser_session_id"] == "pbs_1"
    assert mocks.create_profile.await_args.kwargs["proxy_location"] == ProxyLocation.RESIDENTIAL_ISP
    assert mocks.create_profile.await_args.kwargs["proxy_session_id"] == "abc1234567"


def test_promote_inherits_session_proxy_pin_for_blank_residential_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client, mocks = _build_client(monkeypatch)
    mocks.get_session.return_value = _session(
        generate_browser_profile=True,
        proxy_location=ProxyLocation.RESIDENTIAL_ISP,
        proxy_session_id="abc1234567",
    )
    mocks.retrieve_profile.return_value = "/tmp/session_dir"

    response = client.post(
        "/v1/browser_profiles/",
        json={
            "name": "my profile",
            "browser_session_id": "pbs_1",
            "proxy_location": ProxyLocation.RESIDENTIAL_ISP,
            "proxy_session_id": None,
        },
    )

    assert response.status_code == 200
    assert mocks.create_profile.await_args.kwargs["proxy_location"] == ProxyLocation.RESIDENTIAL_ISP
    assert mocks.create_profile.await_args.kwargs["proxy_session_id"] == "abc1234567"


def _encrypted_session_export_source(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    monkeypatch.setattr(settings, "TEMP_PATH", str(tmp_path / "temp"))
    monkeypatch.setattr(settings, "SKYVERN_ARTIFACT_ENCRYPTION_KEYS", (artifact_root(),))
    monkeypatch.setattr(settings, "SKYVERN_ENCRYPT_BROWSER_PROFILES", True)
    session = tmp_path / "session"
    (session / "Default").mkdir(parents=True)
    (session / "Default" / "Cookies").write_bytes(b"synthetic-session-state")
    return session


def _seed_encrypted_session_export(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[LocalStorage, Path]:
    durable = tmp_path / "durable"
    monkeypatch.setattr(settings, "BROWSER_SESSION_BASE_PATH", str(durable))
    session = _encrypted_session_export_source(monkeypatch, tmp_path)
    storage = LocalStorage()
    asyncio.run(storage.store_browser_profile("org_oss", "pbs_1", str(session)))
    monkeypatch.setattr(settings, "SKYVERN_ENCRYPT_BROWSER_PROFILES", False)
    monkeypatch.setattr(object.__getattribute__(forge_app, "_inst"), "STORAGE", storage)
    return storage, durable / "org_oss" / "profiles" / "pbs_1.zip.enc"


@pytest.mark.parametrize(
    "mode",
    ["legacy", "upload-failed", "legacy-delete-failed", "cancelled", "competing-seal", "cancelled-competing-seal"],
)
def test_failed_promote_does_not_delete_source_blob(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mode: str) -> None:
    client, mocks = _build_client(monkeypatch)
    mocks.get_session.return_value = _session(generate_browser_profile=True)
    if mode != "legacy":
        session = _encrypted_session_export_source(monkeypatch, tmp_path)
        monkeypatch.setattr(settings, "AWS_S3_BUCKET_BROWSER_SESSIONS", "fixture-profiles")
        storage = S3Storage(bucket="fixture-profiles")
        transport = ProfileTransport()
        install_s3_profile_transport(storage, transport, monkeypatch)
        competing = mode.endswith("competing-seal")
        monkeypatch.setattr(settings, "SKYVERN_ENCRYPT_BROWSER_PROFILES", not competing)
        asyncio.run(storage.store_browser_profile("org_oss", "pbs_1", str(session)))
        initial = dict(transport.objects)
        removed_rows: list[str] = []
        mocks.hard_delete_db_profile.side_effect = lambda profile_id, **_: removed_rows.append(profile_id)
        assert next(iter(initial.values())).startswith(FILE_MAGIC) is not competing
        monkeypatch.setattr(settings, "SKYVERN_ENCRYPT_BROWSER_PROFILES", False)
        monkeypatch.setattr(object.__getattribute__(forge_app, "_inst"), "STORAGE", storage)
        if competing:
            get_object_info = transport.get_object_info
            destination, sealed = storage._profile_uris("org_oss", "bp_new")
            checking = asyncio.Event()
            finish_check = asyncio.Event()

            async def competing_stat(uri: str) -> dict | None:
                if uri == sealed and destination in transport.objects:
                    checking.set()
                    if mode == "cancelled-competing-seal":
                        await finish_check.wait()
                    transport.objects[sealed] = b"competing encrypted upload"
                return await get_object_info(uri)

            monkeypatch.setattr(transport, "get_object_info", competing_stat)
            if mode == "cancelled-competing-seal":

                async def cancel_post_upload() -> None:
                    task = asyncio.create_task(
                        browser_profiles_route._create_profile_from_session(
                            organization_id="org_oss", name="my profile", description=None, browser_session_id="pbs_1"
                        )
                    )
                    await asyncio.wait_for(checking.wait(), 5)
                    task.cancel()
                    finish_check.set()
                    with pytest.raises(asyncio.CancelledError):
                        await task

                asyncio.run(cancel_post_upload())
            else:
                response = client.post(
                    "/v1/browser_profiles/", json={"name": "my profile", "browser_session_id": "pbs_1"}
                )
                assert response.status_code == 500
            assert transport.objects == {**initial, sealed: b"competing encrypted upload"}
            assert removed_rows == []
            assert all(not path.exists() for path in transport.paths)
            return
        if mode == "upload-failed":
            transport.error = OSError("destination upload failed")
        elif mode == "legacy-delete-failed":
            transport.fail_delete_uri = next(iter(initial)).replace("pbs_1.zip.enc", "bp_new.zip")
        else:

            async def cancel() -> None:
                transport.pause_upload = True
                transport.upload_started.clear()
                task = asyncio.create_task(
                    browser_profiles_route._create_profile_from_session(
                        organization_id="org_oss", name="my profile", description=None, browser_session_id="pbs_1"
                    )
                )
                await asyncio.wait_for(transport.upload_started.wait(), 5)
                task.cancel()
                transport.upload_released.set()
                with pytest.raises(asyncio.CancelledError):
                    await task

            asyncio.run(cancel())
        if mode != "cancelled":
            response = client.post("/v1/browser_profiles/", json={"name": "my profile", "browser_session_id": "pbs_1"})
            assert response.status_code == 500
        assert transport.objects == initial
        assert removed_rows == ["bp_new"]
        assert all(not path.exists() for path in transport.paths)
        return
    mocks.retrieve_profile.return_value = "/tmp/session_dir"
    mocks.store_profile.side_effect = RuntimeError("s3 upload failed")

    response = client.post("/v1/browser_profiles/", json={"name": "my profile", "browser_session_id": "pbs_1"})

    assert response.status_code == 500
    mocks.hard_delete_db_profile.assert_awaited_once_with("bp_new", organization_id="org_oss")
    mocks.delete_db_profile.assert_not_awaited()
    mocks.delete_profile_blob.assert_awaited_once_with("org_oss", "bp_new", hard_delete=True)


def test_promote_succeeds_even_if_source_reap_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    client, mocks = _build_client(monkeypatch)
    mocks.get_session.return_value = _session(generate_browser_profile=True)
    mocks.retrieve_profile.return_value = "/tmp/session_dir"
    mocks.delete_profile_blob.side_effect = RuntimeError("s3 AccessDenied")

    response = client.post("/v1/browser_profiles/", json={"name": "my profile", "browser_session_id": "pbs_1"})

    assert response.status_code == 200
    mocks.delete_profile_blob.assert_awaited_once()


def test_non_opted_in_session_returns_400(monkeypatch: pytest.MonkeyPatch) -> None:
    client, mocks = _build_client(monkeypatch)
    mocks.get_session.return_value = _session(generate_browser_profile=False)
    mocks.retrieve_profile.return_value = None

    response = client.post("/v1/browser_profiles/", json={"name": "my profile", "browser_session_id": "pbs_1"})

    assert response.status_code == 400
    assert "not configured to generate a browser profile" in response.json()["detail"]
    mocks.store_profile.assert_not_awaited()
    mocks.delete_profile_blob.assert_not_awaited()


def _closing_session() -> PersistentBrowserSession:
    return _session(generate_browser_profile=True, close_requested_at=datetime(2026, 1, 1, 0, 5))


_ENDED = datetime(2026, 1, 1, 0, 6)
# The frontend keeps retrying a save while the 400 carries this wording, so only a retryable miss may use it.
_RETRYABLE_HINT = "persisted profile archive"


def test_save_from_closing_session_waits_for_the_archive_upload(monkeypatch: pytest.MonkeyPatch) -> None:
    client, mocks = _build_client(monkeypatch)
    mocks.get_session.return_value = _closing_session()
    mocks.retrieve_profile.side_effect = [None, "/tmp/session_dir"]
    mocks.profile_exists.side_effect = [False, True]

    response = client.post("/v1/browser_profiles/", json={"name": "my profile", "browser_session_id": "pbs_1"})

    assert response.status_code == 200
    assert mocks.store_profile.await_args.kwargs["directory"] == "/tmp/session_dir"
    mocks.delete_profile_blob.assert_awaited_once_with(organization_id="org_oss", profile_id="pbs_1")
    assert mocks.clock.now < 1


@pytest.mark.parametrize("teardown_finishes", [False, True])
@pytest.mark.parametrize("vendor_capture_archive_written", [False, True])
def test_save_from_closing_session_400s_when_no_archive_arrives(
    monkeypatch: pytest.MonkeyPatch, teardown_finishes: bool, vendor_capture_archive_written: bool
) -> None:
    client, mocks = _build_client(monkeypatch)
    closing = _closing_session()
    if teardown_finishes:
        mocks.get_session.side_effect = [closing, closing.model_copy(update={"completed_at": _ENDED})]
    else:
        mocks.get_session.return_value = closing
    mocks.retrieve_profile.return_value = None
    if vendor_capture_archive_written:
        # A vendor capture's archive exists before its teardown ends; a retried teardown would rewrite it after a
        # promote, so it is promoted only once the row is terminal.
        mocks.saved_at_teardown.return_value = True
        mocks.profile_exists.return_value = True
        mocks.retrieve_profile.return_value = "/tmp/session_dir"

    response = client.post("/v1/browser_profiles/", json={"name": "my profile", "browser_session_id": "pbs_1"})

    if vendor_capture_archive_written and teardown_finishes:
        assert response.status_code == 200
        assert mocks.clock.now == browser_profiles_route._CLOSING_SESSION_ARCHIVE_FIRST_POLL_SECONDS
        return
    assert response.status_code == 400
    # Past the bound teardown may still upload, so the client should retry; once the row is terminal it shouldn't.
    assert (_RETRYABLE_HINT in response.json()["detail"]) is not teardown_finishes
    mocks.create_profile.assert_not_awaited()
    # A row that turns terminal without an archive ends the wait at that poll instead of running out the bound.
    assert mocks.clock.now == (
        browser_profiles_route._CLOSING_SESSION_ARCHIVE_FIRST_POLL_SECONDS
        if teardown_finishes
        else browser_profiles_route._CLOSING_SESSION_ARCHIVE_WAIT_SECONDS
    )


@pytest.mark.parametrize(
    "session",
    [
        pytest.param(_session(generate_browser_profile=True), id="live"),
        pytest.param(
            _session(generate_browser_profile=False, close_requested_at=datetime(2026, 1, 1, 0, 5)),
            id="opted_out_closing",
        ),
        pytest.param(
            _session(
                generate_browser_profile=False, browser_profile_id="bp_x", close_requested_at=datetime(2026, 1, 1, 0, 5)
            ),
            id="pure_reuse_closing",
        ),
        pytest.param(_closing_session().model_copy(update={"completed_at": _ENDED}), id="terminal"),
    ],
)
def test_states_that_cannot_gain_an_archive_400_without_waiting(
    monkeypatch: pytest.MonkeyPatch, session: PersistentBrowserSession
) -> None:
    client, mocks = _build_client(monkeypatch)
    mocks.get_session.return_value = session
    mocks.retrieve_profile.return_value = None

    response = client.post("/v1/browser_profiles/", json={"name": "my profile", "browser_session_id": "pbs_1"})

    assert response.status_code == 400
    mocks.sleep.assert_not_awaited()
    mocks.create_profile.assert_not_awaited()


@pytest.mark.parametrize(
    ("ends_during_wait", "storage_check"),
    [
        pytest.param(True, "finds_archive", id="download_fails_after_the_wait_finds_the_archive"),
        pytest.param(False, "finds_archive", id="download_fails_on_an_ended_session"),
        pytest.param(True, "errors", id="storage_check_errors_while_the_session_ends"),
        pytest.param(False, "errors", id="storage_check_errors_on_an_ended_session"),
    ],
)
def test_a_failed_storage_read_keeps_the_400_retryable(
    monkeypatch: pytest.MonkeyPatch, ends_during_wait: bool, storage_check: str
) -> None:
    # Object-store downloads return None on any error, so only a confirmed miss on an ended session is final.
    client, mocks = _build_client(monkeypatch)
    ended = _closing_session().model_copy(update={"completed_at": _ENDED})

    async def get_session(*_args: object) -> PersistentBrowserSession:
        return _closing_session() if ends_during_wait and mocks.get_session.await_count == 1 else ended

    mocks.get_session.side_effect = get_session
    mocks.retrieve_profile.return_value = None
    if storage_check == "errors":
        mocks.profile_exists.side_effect = RuntimeError("storage unavailable")
    else:
        mocks.profile_exists.return_value = True

    response = client.post("/v1/browser_profiles/", json={"name": "my profile", "browser_session_id": "pbs_1"})

    assert response.status_code == 400
    assert _RETRYABLE_HINT in response.json()["detail"]
    mocks.create_profile.assert_not_awaited()


def test_teardown_finishing_between_the_row_read_and_the_storage_check_still_saves(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Teardown uploads, then stamps completed_at; model both landing just as a poll reads the row.
    client, mocks = _build_client(monkeypatch)
    closing = _closing_session()
    teardown = SimpleNamespace(done=False)

    async def get_session(*_args: object) -> PersistentBrowserSession:
        if mocks.get_session.await_count > 1:
            teardown.done = True
            return closing.model_copy(update={"completed_at": _ENDED})
        return closing

    async def retrieve(**_kwargs: object) -> str | None:
        return "/tmp/session_dir" if teardown.done else None

    async def exists(**_kwargs: object) -> bool:
        return teardown.done

    mocks.get_session.side_effect = get_session
    mocks.retrieve_profile.side_effect = retrieve
    mocks.profile_exists.side_effect = exists

    response = client.post("/v1/browser_profiles/", json={"name": "my profile", "browser_session_id": "pbs_1"})

    assert response.status_code == 200
    assert mocks.store_profile.await_args.kwargs["directory"] == "/tmp/session_dir"


def _consumable_archive(mocks: SimpleNamespace, archives: dict[str, str]) -> None:
    """Storage where a session archive, once uploaded, stays until the save reaps it, as in production."""
    mocks.retrieve_profile.side_effect = lambda organization_id, profile_id: archives.get(profile_id)
    mocks.profile_exists.side_effect = lambda organization_id, profile_id: profile_id in archives
    mocks.delete_profile_blob.side_effect = lambda organization_id, profile_id: archives.pop(profile_id, None)
    mocks.get_db_profile.side_effect = lambda profile_id, organization_id: _profile()


def test_retrying_a_save_whose_response_was_lost_returns_the_same_profile(monkeypatch: pytest.MonkeyPatch) -> None:
    client, mocks = _build_client(monkeypatch)
    mocks.get_session.return_value = _closing_session().model_copy(update={"completed_at": _ENDED})
    _consumable_archive(mocks, {"pbs_1": "/tmp/session_dir"})
    body = {"name": "my profile", "browser_session_id": "pbs_1"}

    first = client.post("/v1/browser_profiles/", json=body)
    retry = client.post("/v1/browser_profiles/", json=body)
    renamed = client.post("/v1/browser_profiles/", json={**body, "name": "another name"})

    assert first.status_code == retry.status_code == 200
    assert retry.json()["browser_profile_id"] == first.json()["browser_profile_id"]
    mocks.create_profile.assert_awaited_once()
    # The archive is already consumed, so a save under another name fails for good instead of making a second copy.
    assert renamed.status_code == 400
    assert _RETRYABLE_HINT not in renamed.json()["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize("same_name", [True, False])
async def test_overlapping_saves_of_a_closing_session_create_one_profile(
    monkeypatch: pytest.MonkeyPatch, same_name: bool
) -> None:
    _, mocks = _build_client(monkeypatch)
    closing = _closing_session()
    archives: dict[str, str] = {}
    teardown = SimpleNamespace(uploaded=False)
    names: list[str] = []

    async def get_session(*_args: object) -> PersistentBrowserSession:
        # Teardown uploads the archive once, about 1 s in, and stamps completed_at shortly after.
        if mocks.clock.now >= 1 and not teardown.uploaded:
            teardown.uploaded = True
            archives["pbs_1"] = "/tmp/session_dir"
        return closing.model_copy(update={"completed_at": _ENDED}) if mocks.clock.now >= 2 else closing

    async def create_profile(**kwargs: object) -> BrowserProfile:
        await asyncio.sleep(0)
        if kwargs["name"] in names:
            raise IntegrityError("duplicate name", None, Exception())
        names.append(str(kwargs["name"]))
        return _profile().model_copy(update={"browser_profile_id": f"bp_{len(names)}", "name": kwargs["name"]})

    _consumable_archive(mocks, archives)
    mocks.get_session.side_effect = get_session
    mocks.create_profile.side_effect = create_profile
    mocks.get_db_profile.side_effect = lambda profile_id, organization_id: _profile().model_copy(
        update={"browser_profile_id": profile_id, "name": names[int(profile_id.removeprefix("bp_")) - 1]}
    )

    async def save(name: str) -> tuple[int, str]:
        try:
            profile = await browser_profiles_route._create_profile_from_session(
                organization_id="org_oss", name=name, description=None, browser_session_id="pbs_1"
            )
        except HTTPException as exc:
            return exc.status_code, str(exc.detail)
        return 200, profile.browser_profile_id

    first = asyncio.create_task(save("my profile"))
    await asyncio.sleep(0)
    second = asyncio.create_task(save("my profile" if same_name else "my profile (retry)"))
    results = await asyncio.gather(first, second)

    assert len(names) == 1
    assert results[0] == (200, "bp_1")
    if same_name:
        assert results[1] == (200, "bp_1")
    else:
        assert results[1][0] == 400


def _run_and_workflow(persist: bool) -> tuple[SimpleNamespace, SimpleNamespace]:
    run = SimpleNamespace(workflow_id="w", workflow_permanent_id="wpid", browser_session_id=None)
    workflow = SimpleNamespace(
        persist_browser_session=persist,
        workflow_permanent_id="wpid",
        workflow_definition=SimpleNamespace(blocks=[], parameters=[]),
    )
    return run, workflow


@pytest.mark.asyncio
async def test_create_from_run_flag_off_no_persist_returns_immediate_400(monkeypatch: pytest.MonkeyPatch) -> None:
    # Legacy byte-for-byte: flag-off + a workflow that doesn't persist -> immediate 400, never polls.
    run, workflow = _run_and_workflow(persist=False)
    monkeypatch.setattr(forge_app.DATABASE.workflow_runs, "get_workflow_run", AsyncMock(return_value=run))
    monkeypatch.setattr(forge_app.DATABASE.workflows, "get_workflow", AsyncMock(return_value=workflow))
    monkeypatch.setattr(
        forge_app.AGENT_FUNCTION, "is_browser_memory_engine_enabled_for_org", AsyncMock(return_value=False)
    )
    retrieve = AsyncMock(return_value=None)
    monkeypatch.setattr(browser_profiles_route, "retrieve_persisted_workflow_browser_snapshot", retrieve)

    with pytest.raises(HTTPException) as exc:
        await browser_profiles_route._create_profile_from_workflow_run(
            organization_id="o", name="n", description=None, workflow_run_id="wr"
        )
    assert exc.value.status_code == 400
    assert "does not persist browser sessions" in exc.value.detail
    retrieve.assert_not_awaited()


@pytest.mark.asyncio
async def test_create_from_run_engine_on_no_persist_polls_instead_of_immediate_400(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Under the engine an archive can exist without persist, so the persist gate is dropped: it polls
    # for the session and only 400s with the poll's message, proving it skipped the legacy persist gate.
    run, workflow = _run_and_workflow(persist=False)
    monkeypatch.setattr(forge_app.DATABASE.workflow_runs, "get_workflow_run", AsyncMock(return_value=run))
    monkeypatch.setattr(forge_app.DATABASE.workflows, "get_workflow", AsyncMock(return_value=workflow))
    monkeypatch.setattr(
        forge_app.AGENT_FUNCTION, "is_browser_memory_engine_enabled_for_org", AsyncMock(return_value=True)
    )
    retrieve = AsyncMock(return_value=None)
    monkeypatch.setattr(browser_profiles_route, "retrieve_persisted_workflow_browser_snapshot", retrieve)
    monkeypatch.setattr(browser_profiles_route, "asyncio", ScopedAsyncio(sleep=AsyncMock()))

    with pytest.raises(HTTPException) as exc:
        await browser_profiles_route._create_profile_from_workflow_run(
            organization_id="o", name="n", description=None, workflow_run_id="wr"
        )
    assert exc.value.status_code == 400
    assert "does not have a persisted session" in exc.value.detail
    retrieve.assert_awaited()


@pytest.mark.asyncio
async def test_persisted_state_dir_exports_engine_sink_for_picked_plain(monkeypatch: pytest.MonkeyPatch) -> None:
    # v32: a plain picked run writes its end-state to browser_sink_profile_id (not persist, not a managed
    # profile), so the poll helper must export that sink. Flag-off must NOT (legacy write-back never wrote
    # the pick, so its archive is untouched starting state) -> falls through to the session archive.
    workflow = SimpleNamespace(
        workflow_permanent_id="wp", workflow_definition=SimpleNamespace(blocks=[], parameters=[])
    )
    run = SimpleNamespace(browser_profile_id="bp_pick", workflow_permanent_id="wp", browser_sink_profile_id="bp_pick")
    monkeypatch.setattr(
        forge_app,
        "DATABASE",
        SimpleNamespace(
            browser_sessions=SimpleNamespace(
                # a plain picked profile is NOT managed -> the managed branch skips it
                get_browser_profile=AsyncMock(
                    return_value=SimpleNamespace(is_managed=False, workflow_permanent_id="wp")
                )
            )
        ),
    )
    retrieve_profile = AsyncMock(return_value=BrowserProfileSnapshot("/tmp/sink", encrypted=True))
    monkeypatch.setattr(
        forge_app,
        "STORAGE",
        SimpleNamespace(
            retrieve_browser_profile_snapshot=retrieve_profile,
            retrieve_browser_session_snapshot=AsyncMock(return_value=None),
        ),
    )
    monkeypatch.setattr(
        forge_app,
        "WORKFLOW_SERVICE",
        SimpleNamespace(get_workflow_browser_session_storage_key=AsyncMock(return_value="k")),
    )

    monkeypatch.setattr(
        forge_app, "AGENT_FUNCTION", SimpleNamespace(is_browser_memory_engine_enabled=AsyncMock(return_value=True))
    )
    snapshot = await retrieve_persisted_workflow_browser_snapshot(
        organization_id="o", workflow=workflow, workflow_run=run
    )
    assert snapshot is not None and snapshot.directory == "/tmp/sink" and snapshot.encrypted

    monkeypatch.setattr(
        forge_app, "AGENT_FUNCTION", SimpleNamespace(is_browser_memory_engine_enabled=AsyncMock(return_value=False))
    )
    assert (
        await retrieve_persisted_workflow_browser_snapshot(organization_id="o", workflow=workflow, workflow_run=run)
        is None
    )


def _running_browser(cookies: list[dict], page_url: str) -> SimpleNamespace:
    context = SimpleNamespace(cookies=AsyncMock(return_value=cookies), close=AsyncMock())
    page = SimpleNamespace(url=page_url, context=context)
    artifacts = BrowserArtifacts()
    artifacts._capture_profile_seed = (context, False)
    return SimpleNamespace(
        browser_context=context,
        browser_artifacts=artifacts,
        get_working_page=AsyncMock(return_value=page),
        close=AsyncMock(),
    )


def _capture_signin_seed(mocks: SimpleNamespace) -> list[list[dict]]:
    seeds: list[list[dict]] = []

    async def _store(*, organization_id: str, profile_id: str, directory: str, require_encryption: bool) -> None:
        seeds.append(json.loads((Path(directory) / SIGNIN_COOKIES_FILENAME).read_text()))

    mocks.store_profile.side_effect = _store
    return seeds


@pytest.mark.asyncio
async def test_running_session_profile_saves_sign_in_cookies_and_leaves_session_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _client, mocks = _build_client(monkeypatch)
    mocks.get_session.return_value = _session(proxy_location=ProxyLocation.RESIDENTIAL_ISP, proxy_session_id="ps_1")
    browser = _running_browser(
        [
            {"name": "sid", "value": "1", "domain": "portal.example.com", "path": "/"},
            {"name": "member", "value": "2", "domain": "members.example.com", "path": "/"},
            {"name": "ad", "value": "3", "domain": "tracker.example.org", "path": "/"},
        ],
        page_url="https://members.example.com/home",
    )
    mocks.observe_session.return_value = browser
    seeds = _capture_signin_seed(mocks)

    profile, count = await browser_profiles_route.create_profile_from_running_session(
        organization_id="org_oss",
        browser_session_id="pbs_1",
        login_urls=["https://portal.example.com/login"],
        name="Sign-in for portal.example.com",
        description=None,
    )

    assert (profile, count) == (_profile(), 2)
    assert [c["name"] for c in seeds[0]] == ["sid", "member"]
    assert mocks.create_profile.await_args.kwargs["proxy_session_id"] == "ps_1"
    mocks.release_observed_session.assert_awaited_once_with("pbs_1", browser)
    browser.get_working_page.assert_awaited_once_with(prune_excess_pages=False)
    browser.close.assert_not_awaited()
    browser.browser_context.close.assert_not_awaited()
    mocks.retrieve_profile.assert_not_awaited()
    mocks.delete_profile_blob.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("seed", "oauth_consent"),
    [
        ("unseeded", True),
        ("unseeded", False),
        ("actual-legacy", False),
        ("actual-legacy-reader", False),
        ("actual-protected", False),
        ("actual-load-miss", False),
        ("remote-legacy", False),
        ("remote-legacy-default", False),
        ("remote-legacy-invalid-roots", False),
        ("actual-protected-no-root", False),
        ("remote-protected", False),
        ("remote-protected-no-root", False),
        ("remote-unknown", False),
        ("remote-unknown-no-root", False),
        ("remote-unknown-writer", False),
        ("recorded-load-miss", False),
        ("remote-relaunched-no-root", False),
        ("remote-same-id-replaced", False),
    ],
)
async def test_running_session_profile_keeps_only_the_named_sites_cookies(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, seed: str, oauth_consent: bool
) -> None:
    login_urls = ["https://app.example.com/login"]
    page_url = "https://app.example.com/home"
    if oauth_consent:
        page_url = "https://accounts.example.net/signin/consent"
    else:
        login_urls.append("https://accounts.example.net/o/oauth2")
    _client, mocks = _build_client(monkeypatch)
    seed_id = None if seed in {"unseeded", "remote-unknown-writer"} else "bp_seed"
    load_miss = seed in {"recorded-load-miss", "actual-load-miss"}
    mocks.get_session.return_value = _session(
        browser_profile_id=seed_id, browser_profile_loaded=bool(seed_id and not load_miss)
    )
    directory = _encrypted_session_export_source(monkeypatch, tmp_path)
    monkeypatch.setattr(settings, "AWS_S3_BUCKET_BROWSER_SESSIONS", "fixture-profiles")
    storage = S3Storage(bucket="fixture-profiles")
    transport = ProfileTransport()
    install_s3_profile_transport(storage, transport, monkeypatch)
    protected_seed = seed in {
        "actual-protected",
        "actual-protected-no-root",
        "remote-protected",
        "remote-protected-no-root",
        "remote-same-id-replaced",
    }
    monkeypatch.setattr(settings, "SKYVERN_ENCRYPT_BROWSER_PROFILES", protected_seed)
    if seed_id and not load_miss and seed != "remote-unknown":
        await storage.store_browser_profile("org_oss", seed_id, str(directory))
    monkeypatch.setattr(settings, "SKYVERN_ENCRYPT_BROWSER_PROFILES", seed == "remote-unknown-writer")
    if seed == "remote-same-id-replaced":
        assert seed_id is not None
        launched = await storage.retrieve_browser_profile_snapshot("org_oss", seed_id)
        assert launched is not None and launched.encrypted
        await storage.delete_browser_profile("org_oss", seed_id, hard_delete=True)
        await storage.store_browser_profile("org_oss", seed_id, str(directory))
        replacement = await storage.retrieve_browser_profile_snapshot("org_oss", seed_id)
        assert replacement is not None and not replacement.encrypted
    if seed.endswith("-no-root") or seed in {"actual-load-miss", "actual-legacy", "unseeded", "remote-legacy-default"}:
        monkeypatch.setattr(settings, "SKYVERN_ARTIFACT_ENCRYPTION_KEYS", ())
    elif seed == "remote-legacy-invalid-roots":
        monkeypatch.setattr(settings, "SKYVERN_ARTIFACT_ENCRYPTION_KEYS", (SecretStr("invalid-fixture-root"),))
    source = dict(transport.objects)
    monkeypatch.setattr(object.__getattribute__(forge_app, "_inst"), "STORAGE", storage)
    browser = _running_browser(
        [
            {"name": "app_sid", "value": "1", "domain": "app.example.com", "path": "/"},
            {"name": "SID", "value": "2", "domain": ".example.net", "path": "/"},
        ],
        page_url=page_url,
    )
    if seed.startswith(("actual-legacy", "actual-protected")):
        browser.browser_artifacts.applied_browser_profile_id = seed_id
        browser.browser_artifacts._seed_profile_encrypted = protected_seed
    if seed == "actual-load-miss":
        browser.browser_artifacts.mark_seed_load_failed()
    if seed.startswith("remote-") or seed == "recorded-load-miss":
        context = browser.browser_context
        if seed.startswith("remote-unknown") or seed == "recorded-load-miss":
            browser.browser_artifacts._capture_profile_seed = None
        else:
            if seed == "remote-relaunched-no-root":
                context = object()
            browser.browser_artifacts._capture_profile_seed = (context, protected_seed)
    mocks.observe_session.return_value = browser

    save = browser_profiles_route.create_profile_from_running_session(
        organization_id="org_oss",
        browser_session_id="pbs_1",
        login_urls=login_urls,
        name="Sign-in for app.example.com",
        description=None,
    )
    if seed.endswith("-no-root") and seed != "remote-unknown-no-root":
        with pytest.raises(RuntimeError, match="SKYVERN_ARTIFACT_ENCRYPTION_KEYS"):
            await save
        assert transport.objects == source
        return

    profile, count = await save
    assert (profile, count) == (_profile(), 1)
    snapshot = await storage.retrieve_browser_profile_snapshot("org_oss", "bp_new")
    protected = protected_seed or seed == "remote-unknown-writer"
    assert snapshot is not None and snapshot.encrypted is protected
    seeds = json.loads((Path(snapshot.directory) / SIGNIN_COOKIES_FILENAME).read_text())
    assert [c["name"] for c in seeds] == ["app_sid"]
    assert all(transport.objects[uri] == payload for uri, payload in source.items())


@pytest.mark.asyncio
async def test_running_session_profile_raises_when_the_live_browser_is_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _client, mocks = _build_client(monkeypatch)
    mocks.get_session.return_value = _session()
    mocks.observe_session.return_value = None

    with pytest.raises(RuntimeError, match="not reachable"):
        await browser_profiles_route.create_profile_from_running_session(
            organization_id="org_oss",
            browser_session_id="pbs_1",
            login_urls=["https://portal.example.com/login"],
            name="Sign-in for portal.example.com",
            description=None,
        )

    mocks.create_profile.assert_not_awaited()


@pytest.mark.asyncio
async def test_running_session_profile_without_matching_cookie_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _client, mocks = _build_client(monkeypatch)
    mocks.get_session.return_value = _session()
    browser = _running_browser(
        [{"name": "ad", "value": "3", "domain": "tracker.example.org", "path": "/"}],
        page_url="https://portal.example.com/login",
    )
    mocks.observe_session.return_value = browser

    result = await browser_profiles_route.create_profile_from_running_session(
        organization_id="org_oss",
        browser_session_id="pbs_1",
        login_urls=["https://portal.example.com/login"],
        name="Sign-in for portal.example.com",
        description=None,
    )

    assert result == (None, 0)
    mocks.create_profile.assert_not_awaited()
    mocks.store_profile.assert_not_awaited()
    mocks.release_observed_session.assert_awaited_once_with("pbs_1", browser)
    browser.browser_context.close.assert_not_awaited()

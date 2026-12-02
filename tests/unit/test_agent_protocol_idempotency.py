import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import yaml
from fastapi import HTTPException
from sqlalchemy import func, select
from starlette.requests import Request

from skyvern.exceptions import SkyvernHTTPException
from skyvern.forge import app
from skyvern.forge.agent_functions import AuditEvent
from skyvern.forge.api_app import create_api_app, handle_skyvern_http_exception
from skyvern.forge.sdk.db.agent_db import AgentDB, _build_engine
from skyvern.forge.sdk.db.models import OutputParameterModel, WorkflowModel
from skyvern.forge.sdk.db.repositories import workflows as workflows_repository
from skyvern.forge.sdk.ember.workflow_yaml import _process_workflow_yaml
from skyvern.forge.sdk.routes import agent_protocol
from skyvern.forge.sdk.routes.ember import (
    _commit_staged_workflow,
    _restore_workflow_definition,
    ember_apply_proposed_workflow,
)
from skyvern.forge.sdk.schemas.ember import EmberApplyProposedWorkflowRequest
from skyvern.forge.sdk.schemas.organizations import Organization
from skyvern.forge.sdk.services import org_auth_service
from skyvern.forge.sdk.workflow.exceptions import FailedToCreateWorkflow, NonTerminalFinallyBlock
from skyvern.forge.sdk.workflow.models.block import NavigationBlock
from skyvern.forge.sdk.workflow.models.parameter import OutputParameter
from skyvern.forge.sdk.workflow.models.workflow import Workflow, WorkflowDefinition
from skyvern.forge.sdk.workflow.service import WorkflowService
from skyvern.forge.sdk.workflow.validation import (
    MAX_WORKFLOW_VALIDATION_BLOCK_COUNT,
    MAX_WORKFLOW_VALIDATION_LOOP_DEPTH,
    WorkflowValidationTooComplex,
)
from skyvern.schemas.workflows import WorkflowRequest, WorkflowStatus
from tests.unit.conftest import SqliteEngineFactory
from tests.unit.force_stub_app import start_forge_stub_app
from tests.unit.shared_route_app import shared_route_app

start_forge_stub_app()

WORKFLOW_CREATE_PAYLOAD = {
    "json_definition": {
        "title": "Replay test agent",
        "workflow_definition": {
            "parameters": [],
            "blocks": [{"label": "visit_page", "block_type": "task", "url": "https://example.com"}],
        },
    }
}


def _agent_db(sqlite_engine_factory: SqliteEngineFactory) -> AgentDB:
    engine = sqlite_engine_factory(build_engine=_build_engine)
    return AgentDB(str(engine.url), db_engine=engine)


IDEMPOTENCY_KEY_ERROR_DETAIL = "Idempotency-Key must contain 1 to 255 visible ASCII bytes."

REJECTED_IDEMPOTENCY_KEYS = {
    "empty": "",
    "whitespace_only": "   ",
    "tab": "\t",
    "trailing_newline": "replay-key\n",
    "embedded_newline": "replay\nkey",
    "control_byte": "replay\x07key",
    "delete_byte": "replay\x7fkey",
    "non_ascii": "replay-kéy",
    # The first length over the limit: longer keys sit on the same side of the one length bound.
    "256_bytes": "a" * 256,
}


@pytest.mark.asyncio
async def test_validate_entrypoint_reports_credential_reference_in_note(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_engine_factory: SqliteEngineFactory,
) -> None:
    definition = {
        "title": "Validation test agent",
        "workflow_definition": {
            "parameters": [
                {
                    "parameter_type": "credential",
                    "key": "login",
                    "credential_id": "cred_test",
                }
            ],
            "blocks": [
                {
                    "block_type": "navigation",
                    "label": "open_page",
                    "navigation_goal": "Open the page",
                    "notes": "Use {{ login }} to sign in",
                }
            ],
        },
    }

    async with idempotency_lab(monkeypatch, sqlite_engine_factory) as lab:
        response = await lab.validate(definition)

    assert response.status_code == 200
    assert response.json()["valid"] is True
    assert response.json()["problems"] == [
        {
            "block_label": "open_page",
            "path": "workflow_definition.blocks[0].notes",
            "field": "notes",
            "code": "credential_in_note",
            "severity": "warning",
            "message": "Notes can't use a credential input.",
        }
    ]


@dataclass
class IdempotencyLab:
    """Loopback create-workflow router over synthetic SQLite with every post-validation seam counted."""

    client: httpx.AsyncClient
    database: AgentDB
    organization: Organization
    calls: dict[str, int] = field(default_factory=dict)

    async def create(
        self,
        key: str | None = None,
        payload: dict[str, Any] = WORKFLOW_CREATE_PAYLOAD,
    ) -> httpx.Response:
        # Raw latin-1 bytes: httpx refuses non-ASCII str header values, but the ASGI layer decodes
        # header bytes as latin-1, so this reproduces exactly what reaches the route on the wire.
        headers = [] if key is None else [(b"Idempotency-Key", key.encode("latin-1"))]
        return await self.client.post("/v1/agents", headers=headers, json=payload)

    async def validate(self, definition: dict[str, Any]) -> httpx.Response:
        return await self.client.post("/v1/agents/validate", json=definition)

    async def count_workflows(self) -> int | None:
        async with self.database.Session() as session:
            return await session.scalar(
                select(func.count())
                .select_from(WorkflowModel)
                .where(WorkflowModel.organization_id == self.organization.organization_id)
            )


@asynccontextmanager
async def idempotency_lab(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_engine_factory: SqliteEngineFactory,
) -> AsyncIterator[IdempotencyLab]:
    database = _agent_db(sqlite_engine_factory)
    organization = await database.organizations.create_organization(
        organization_name="Test",
        organization_id="o_test",
    )
    workflow_service = WorkflowService()
    calls: dict[str, int] = {}

    def track(seam: str, original: object) -> object:
        async def tracked(*args: object, **kwargs: object) -> object:
            calls[seam] = calls.get(seam, 0) + 1
            return await original(*args, **kwargs)  # type: ignore[operator]

        return tracked

    calculate_sha256 = agent_protocol.calculate_sha256
    acquire_lock = database.workflows.acquire_workflow_creation_lock

    def tracked_capture(*args: object, **kwargs: object) -> None:
        calls["analytics"] = calls.get("analytics", 0) + 1

    def tracked_hash(value: str) -> str:
        calls["hash"] = calls.get("hash", 0) + 1
        return calculate_sha256(value)

    @asynccontextmanager
    async def counted_lock(lock_key: str) -> AsyncIterator[None]:
        calls["lock"] = calls.get("lock", 0) + 1
        async with acquire_lock(lock_key):
            yield

    monkeypatch.setattr(agent_protocol.analytics, "capture", tracked_capture)
    monkeypatch.setattr(agent_protocol, "calculate_sha256", tracked_hash)
    monkeypatch.setattr(database.workflows, "acquire_workflow_creation_lock", counted_lock)
    for seam, name in (
        ("lookup", "get_workflow_by_permanent_id"),
        ("title", "resolve_workflow_creation_title"),
        ("create", "create_workflow_from_request"),
    ):
        monkeypatch.setattr(workflow_service, name, track(seam, getattr(workflow_service, name)))
    monkeypatch.setattr(app, "DATABASE", database)
    monkeypatch.setattr(app, "WORKFLOW_SERVICE", workflow_service)

    fastapi_app = shared_route_app(monkeypatch)
    fastapi_app.dependency_overrides[org_auth_service.get_current_org] = lambda: organization
    fastapi_app.dependency_overrides[org_auth_service.get_current_user_id_or_none] = lambda: "u_test"
    fastapi_app.add_exception_handler(SkyvernHTTPException, handle_skyvern_http_exception)

    transport = httpx.ASGITransport(app=fastapi_app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield IdempotencyLab(
                client=client,
                database=database,
                organization=organization,
                calls=calls,
            )
    finally:
        await database.engine.dispose()


@pytest.mark.asyncio
@pytest.mark.parametrize("case", sorted(REJECTED_IDEMPOTENCY_KEYS))
async def test_create_workflow_rejects_malformed_idempotency_key_before_any_work(
    case: str,
    monkeypatch: pytest.MonkeyPatch,
    sqlite_engine_factory: SqliteEngineFactory,
) -> None:
    key = REJECTED_IDEMPOTENCY_KEYS[case]
    async with idempotency_lab(monkeypatch, sqlite_engine_factory) as lab:
        response = await lab.create(key)

        assert response.status_code == 422
        assert response.json() == {"detail": IDEMPOTENCY_KEY_ERROR_DETAIL}
        if len(key) > 16:
            assert key not in response.text
        assert await lab.count_workflows() == 0
        assert lab.calls == {}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [{"yaml_definition": None, "json_definition": None}, {"yaml_definition": ""}],
    ids=["explicit_nulls", "empty_yaml"],
)
async def test_create_workflow_without_definition_returns_422(
    payload: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    sqlite_engine_factory: SqliteEngineFactory,
) -> None:
    async with idempotency_lab(monkeypatch, sqlite_engine_factory) as lab:
        response = await lab.client.post("/v1/agents", json=payload)

        assert response.status_code == 422
        assert response.json() == {
            "detail": "Invalid workflow definition. Workflow should be provided in either yaml or json format."
        }
        assert await lab.count_workflows() == 0
        assert set(lab.calls) == {"analytics"}


def test_validate_idempotency_key_rejects_multibyte_by_encoded_length() -> None:
    # 128 characters, 256 UTF-8 bytes: a character-count bound would accept this. ASGI decodes
    # header bytes as latin-1, so only a non-HTTP caller can hand the validator such a string.
    # The Depends() wiring itself (alias, 422, detail body) stays covered end-to-end by
    # test_create_workflow_rejects_malformed_idempotency_key_before_any_work below.
    key = "é" * 128
    assert len(key) < 255 < len(key.encode("utf-8"))

    with pytest.raises(HTTPException) as rejection:
        agent_protocol.validate_idempotency_key(key)

    assert rejection.value.status_code == 422
    assert rejection.value.detail == IDEMPOTENCY_KEY_ERROR_DETAIL


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "key",
    [None, "a", "a" * 255],
    ids=["missing_header", "1_byte", "255_bytes"],
)
async def test_create_workflow_accepts_idempotency_key_within_bounds(
    key: str | None,
    monkeypatch: pytest.MonkeyPatch,
    sqlite_engine_factory: SqliteEngineFactory,
) -> None:
    audit_events: list[AuditEvent] = []

    async def record_audit_event(_principal: object, event: AuditEvent) -> None:
        audit_events.append(event)

    monkeypatch.setattr(app.AGENT_FUNCTION, "record_audit_event", record_audit_event)
    monkeypatch.setattr(agent_protocol, "get_request_principal", lambda: None)
    async with idempotency_lab(monkeypatch, sqlite_engine_factory) as lab:
        created = await lab.create(key)
        replayed = await lab.create(key)

        assert created.status_code == 200
        assert replayed.status_code == 200
        assert [event.action for event in audit_events] == ["workflow.create"] * (2 if key is None else 1)
        if key is None:
            assert replayed.json()["workflow_permanent_id"] != created.json()["workflow_permanent_id"]
            assert await lab.count_workflows() == 2
            assert set(lab.calls) == {"analytics", "title", "create"}
        else:
            assert replayed.json()["workflow_permanent_id"] == created.json()["workflow_permanent_id"]
            assert await lab.count_workflows() == 1
            # Counters the rejection tests assert are empty; an accepted key must trip every one.
            assert set(lab.calls) == {"analytics", "hash", "lookup", "title", "lock", "create"}


@pytest.mark.asyncio
async def test_idempotent_create_rejects_masked_inline_secrets(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_engine_factory: SqliteEngineFactory,
) -> None:
    payload = {
        "json_definition": {
            "title": "Masked secret import",
            "workflow_definition": {
                "parameters": [],
                "blocks": [
                    {
                        "label": "download_file",
                        "block_type": "file_download",
                        "navigation_goal": "Download the file",
                        "download_target": "sftp",
                        "sftp_host": "sftp.example.invalid",
                        "sftp_username": "synthetic-user",
                        "sftp_private_key": "[REDACTED]",
                    }
                ],
            },
        }
    }
    async with idempotency_lab(monkeypatch, sqlite_engine_factory) as lab:
        response = await lab.create("masked-secret-key", payload)

        assert response.status_code == 422
        assert "Re-enter the secret" in response.json()["detail"]
        assert await lab.count_workflows() == 0


@pytest.mark.asyncio
async def test_create_workflow_honors_idempotency_key(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_engine_factory: SqliteEngineFactory,
) -> None:
    audit_events: list[AuditEvent] = []

    async def record_audit_event(_principal: object, event: AuditEvent) -> None:
        audit_events.append(event)

    monkeypatch.setattr(app.AGENT_FUNCTION, "record_audit_event", record_audit_event)
    monkeypatch.setattr(agent_protocol, "get_request_principal", lambda: None)
    database = _agent_db(sqlite_engine_factory)
    organization = await database.organizations.create_organization(
        organization_name="Test",
        organization_id="o_test",
    )
    workflow_service = WorkflowService()
    creation_started = asyncio.Event()
    allow_creation_to_finish = asyncio.Event()
    replay_reached_creation = asyncio.Event()
    create_workflow = database.workflows.create_workflow
    workflow_creation_lock = getattr(database.workflows, "acquire_workflow_creation_lock", None)
    lock_calls = 0

    if workflow_creation_lock is not None:

        @asynccontextmanager
        async def tracked_workflow_creation_lock(lock_key: str) -> AsyncIterator[None]:
            nonlocal lock_calls
            lock_calls += 1
            if lock_calls == 2:
                replay_reached_creation.set()
            async with workflow_creation_lock(lock_key):
                yield

        monkeypatch.setattr(database.workflows, "acquire_workflow_creation_lock", tracked_workflow_creation_lock)

    async def delayed_create_workflow(*args: Any, **kwargs: Any) -> Any:
        creation_started.set()
        await allow_creation_to_finish.wait()
        return await create_workflow(*args, **kwargs)

    monkeypatch.setattr(database.workflows, "create_workflow", delayed_create_workflow)
    monkeypatch.setattr(app, "DATABASE", database)
    monkeypatch.setattr(app, "WORKFLOW_SERVICE", workflow_service)

    fastapi_app = shared_route_app(monkeypatch)
    fastapi_app.dependency_overrides[org_auth_service.get_current_org] = lambda: organization
    fastapi_app.dependency_overrides[org_auth_service.get_current_user_id_or_none] = lambda: "u_test"
    try:
        transport = httpx.ASGITransport(app=fastapi_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            original_request = asyncio.create_task(
                client.post(
                    "/v1/agents",
                    headers={"Idempotency-Key": "replay-key"},
                    json=WORKFLOW_CREATE_PAYLOAD,
                )
            )
            await asyncio.wait_for(creation_started.wait(), timeout=5)
            replay_request = asyncio.create_task(
                client.post(
                    "/v1/agents",
                    headers={"Idempotency-Key": "replay-key"},
                    json=WORKFLOW_CREATE_PAYLOAD,
                )
            )
            await asyncio.wait_for(replay_reached_creation.wait(), timeout=5)
            allow_creation_to_finish.set()
            original, replay = await asyncio.gather(original_request, replay_request)

            assert original.status_code == 200
            assert replay.status_code == 200
            assert replay.json() == original.json()
            assert len(original.json()["workflow_definition"]["blocks"]) == 1
            assert replay.json()["workflow_id"] == original.json()["workflow_id"]
            assert replay.json()["workflow_permanent_id"] == original.json()["workflow_permanent_id"]
            assert [event.action for event in audit_events] == ["workflow.create"]
            async with database.Session() as session:
                active_row_count = await session.scalar(
                    select(func.count())
                    .select_from(WorkflowModel)
                    .where(WorkflowModel.organization_id == organization.organization_id)
                    .where(WorkflowModel.deleted_at.is_(None))
                )
            assert active_row_count == 1

            distinct = await client.post(
                "/v1/agents",
                headers={"Idempotency-Key": "distinct-key"},
                json=WORKFLOW_CREATE_PAYLOAD,
            )

            assert distinct.status_code == 200
            assert distinct.json()["workflow_id"] != original.json()["workflow_id"]
            assert distinct.json()["workflow_permanent_id"] != original.json()["workflow_permanent_id"]
            assert [event.action for event in audit_events] == ["workflow.create", "workflow.create"]
            async with database.Session() as session:
                active_row_count = await session.scalar(
                    select(func.count())
                    .select_from(WorkflowModel)
                    .where(WorkflowModel.organization_id == organization.organization_id)
                    .where(WorkflowModel.deleted_at.is_(None))
                )
            assert active_row_count == 2

            await workflow_service.soft_delete_workflow_by_permanent_id(
                original.json()["workflow_permanent_id"],
                organization.organization_id,
            )
            deleted_replay = await client.post(
                "/v1/agents",
                headers={"Idempotency-Key": "replay-key"},
                json=WORKFLOW_CREATE_PAYLOAD,
            )

        assert deleted_replay.status_code == 200
        assert deleted_replay.json()["workflow_id"] == original.json()["workflow_id"]
        assert [event.action for event in audit_events] == ["workflow.create", "workflow.create"]
    finally:
        await database.engine.dispose()


@pytest.mark.asyncio
async def test_create_workflow_idempotency_wait_deadline_returns_conflict(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_engine_factory: SqliteEngineFactory,
) -> None:
    database = _agent_db(sqlite_engine_factory)
    organization = await database.organizations.create_organization(
        organization_name="Test",
        organization_id="o_test",
    )
    monkeypatch.setattr(app, "DATABASE", database)
    monkeypatch.setattr(app, "WORKFLOW_SERVICE", WorkflowService())

    fastapi_app = shared_route_app(monkeypatch)
    fastapi_app.dependency_overrides[org_auth_service.get_current_org] = lambda: organization
    fastapi_app.dependency_overrides[org_auth_service.get_current_user_id_or_none] = lambda: "u_test"

    try:
        transport = httpx.ASGITransport(app=fastapi_app)
        async with database.workflows.acquire_workflow_creation_lock("held"):
            monkeypatch.setattr(
                workflows_repository,
                "WORKFLOW_CREATION_LOCK_TIMEOUT_SECONDS",
                0,
                raising=False,
            )
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                # The lock deadline under test is WORKFLOW_CREATION_LOCK_TIMEOUT_SECONDS=0
                # (set above) — the endpoint answers 409 immediately. This outer wait_for is
                # only a hang guard for a broken deadline path; 1s of wall clock proved too
                # tight for a loaded CI shard (full-app ASGI + sqlite setup), so keep the
                # guard generous rather than timing-sensitive.
                response = await asyncio.wait_for(
                    client.post(
                        "/v1/agents",
                        headers={"Idempotency-Key": "blocked-key"},
                        json=WORKFLOW_CREATE_PAYLOAD,
                    ),
                    timeout=10,
                )

        assert response.status_code == 409
        assert response.json() == {"detail": "Workflow creation with this idempotency key is still in progress."}
    finally:
        await database.engine.dispose()


@pytest.mark.asyncio
async def test_create_workflow_idempotency_database_timeout_is_not_conflict(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_engine_factory: SqliteEngineFactory,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async with idempotency_lab(monkeypatch, sqlite_engine_factory) as lab:

        @asynccontextmanager
        async def database_timeout(_lock_key: str | None = None) -> AsyncIterator[None]:
            raise TimeoutError("database timed out")
            yield

        monkeypatch.setattr(lab.database.workflows, "_workflow_creation_transaction", database_timeout)

        with caplog.at_level(logging.ERROR):
            response = await lab.create("database-timeout-key")

        assert response.status_code == 500
        assert response.json() == {"detail": "Failed to create workflow. Error: An unexpected error occurred"}
        assert "database timed out" in caplog.text
        assert "database timed out" not in response.text
        assert await lab.count_workflows() == 0


@pytest.mark.asyncio
async def test_create_workflow_idempotency_post_commit_failure_preserves_workflow(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_engine_factory: SqliteEngineFactory,
) -> None:
    database = _agent_db(sqlite_engine_factory)
    organization = await database.organizations.create_organization(
        organization_name="Test",
        organization_id="o_test",
    )
    workflow_service = WorkflowService()
    hook_started = asyncio.Event()
    first_save_at: object | None = None

    async def record_first_save_at(
        organization_id: str,
        edited_by: str | None,
        workflow_permanent_id: str | None = None,
        *,
        workflow: Workflow | None = None,
        version: int | None = None,
        status: WorkflowStatus | None = None,
        actor_user_id: str | None = None,
        created_via: str | None = None,
        previous_definition: WorkflowDefinition | None = None,
        previous_definition_known: bool = False,
    ) -> None:
        nonlocal first_save_at
        first_save_at = object()
        hook_started.set()

    async def fail_cache_invalidation(*_args: object, **_kwargs: object) -> None:
        try:
            await asyncio.wait_for(hook_started.wait(), timeout=0.1)
        except TimeoutError:
            pass
        raise RuntimeError("cache invalidation failed")

    monkeypatch.setattr(app, "DATABASE", database)
    monkeypatch.setattr(app, "WORKFLOW_SERVICE", workflow_service)
    monkeypatch.setattr(app.AGENT_FUNCTION, "on_workflow_saved", record_first_save_at)
    monkeypatch.setattr(workflow_service, "maybe_delete_cached_code", fail_cache_invalidation)

    try:
        with pytest.raises(FailedToCreateWorkflow, match="An unexpected error occurred") as raised:
            await agent_protocol.create_workflow(
                data=WorkflowRequest.model_validate(WORKFLOW_CREATE_PAYLOAD),
                folder_id=None,
                current_org=organization,
                user_id="u_test",
                idempotency_key="rollback-key",
            )
        assert "cache invalidation failed" not in str(raised.value)
        assert "cache invalidation failed" in str(raised.value.__cause__)

        assert first_save_at is not None
        async with database.Session() as session:
            persisted_workflow = (
                await session.scalars(
                    select(WorkflowModel)
                    .where(WorkflowModel.organization_id == organization.organization_id)
                    .where(WorkflowModel.deleted_at.is_(None))
                )
            ).one()
        assert len(persisted_workflow.workflow_definition["blocks"]) == 1

        replay = await agent_protocol.create_workflow(
            data=WorkflowRequest.model_validate(WORKFLOW_CREATE_PAYLOAD),
            folder_id=None,
            current_org=organization,
            user_id="u_test",
            idempotency_key="rollback-key",
        )
        assert replay.workflow_id == persisted_workflow.workflow_id
    finally:
        await database.engine.dispose()


@pytest.mark.asyncio
async def test_create_workflow_idempotency_generates_title_before_lock(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_engine_factory: SqliteEngineFactory,
) -> None:
    database = _agent_db(sqlite_engine_factory)
    organization = await database.organizations.create_organization(
        organization_name="Test",
        organization_id="o_test",
    )
    workflow_service = WorkflowService()
    workflow_creation_lock = database.workflows.acquire_workflow_creation_lock
    events: list[str] = []

    async def generate_title(*_args: object, **_kwargs: object) -> str:
        events.append("title")
        return "Generated title"

    @asynccontextmanager
    async def tracked_workflow_creation_lock(lock_key: str) -> AsyncIterator[None]:
        events.append("lock")
        async with workflow_creation_lock(lock_key):
            yield

    monkeypatch.setattr(app, "DATABASE", database)
    monkeypatch.setattr(app, "WORKFLOW_SERVICE", workflow_service)
    monkeypatch.setattr(database.workflows, "acquire_workflow_creation_lock", tracked_workflow_creation_lock)
    monkeypatch.setattr("skyvern.forge.sdk.workflow.service.generate_workflow_title", generate_title)
    request = WorkflowRequest.model_validate(WORKFLOW_CREATE_PAYLOAD)
    assert request.json_definition is not None
    request.json_definition.title = "New Agent"

    try:
        workflow = await agent_protocol.create_workflow(
            data=request,
            folder_id=None,
            current_org=organization,
            user_id="u_test",
            idempotency_key="title-key",
        )

        assert workflow.title == "Generated title"
        assert events == ["title", "lock"]
    finally:
        await database.engine.dispose()


@pytest.mark.asyncio
async def test_create_workflow_idempotency_releases_lock_before_post_commit_work(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_engine_factory: SqliteEngineFactory,
) -> None:
    database = _agent_db(sqlite_engine_factory)
    organization = await database.organizations.create_organization(
        organization_name="Test",
        organization_id="o_test",
    )
    workflow_service = WorkflowService()
    workflow_creation_lock = database.workflows.acquire_workflow_creation_lock
    validate_parameters = workflow_service._validate_and_normalize_credential_rotation_parameters
    events: list[str] = []

    async def tracked_validation(parameters: list[object], tracked_organization: Organization) -> None:
        events.append("pre_write")
        await validate_parameters(parameters, tracked_organization)

    @asynccontextmanager
    async def tracked_workflow_creation_lock(lock_key: str) -> AsyncIterator[None]:
        events.append("lock_enter")
        async with workflow_creation_lock(lock_key):
            yield
        events.append("lock_exit")

    async def tracked_post_commit(*_args: object, **_kwargs: object) -> None:
        events.append("post_commit")
        async with database.Session() as session:
            persisted_workflow = (
                await session.scalars(
                    select(WorkflowModel)
                    .where(WorkflowModel.organization_id == organization.organization_id)
                    .where(WorkflowModel.deleted_at.is_(None))
                )
            ).one()
        assert len(persisted_workflow.workflow_definition["blocks"]) == 1

    def tracked_saved_hook(
        *,
        organization_id: str,
        edited_by: str | None,
        workflow_permanent_id: str,
        workflow: Workflow | None = None,
        version: int | None = None,
        status: WorkflowStatus | None = None,
        actor_user_id: str | None = None,
        created_via: str | None = None,
        previous_definition: WorkflowDefinition | None = None,
        previous_definition_known: bool = False,
    ) -> None:
        events.append("saved_hook")

    monkeypatch.setattr(app, "DATABASE", database)
    monkeypatch.setattr(app, "WORKFLOW_SERVICE", workflow_service)
    monkeypatch.setattr(workflow_service, "_validate_and_normalize_credential_rotation_parameters", tracked_validation)
    monkeypatch.setattr(database.workflows, "acquire_workflow_creation_lock", tracked_workflow_creation_lock)
    monkeypatch.setattr(workflow_service, "maybe_delete_cached_code", tracked_post_commit)
    monkeypatch.setattr(workflow_service, "schedule_workflow_saved_hook", tracked_saved_hook)

    try:
        await agent_protocol.create_workflow(
            data=WorkflowRequest.model_validate(WORKFLOW_CREATE_PAYLOAD),
            folder_id=None,
            current_org=organization,
            user_id="u_test",
            idempotency_key="lock-order-key",
        )

        assert events == ["pre_write", "lock_enter", "lock_exit", "saved_hook", "post_commit"]
    finally:
        await database.engine.dispose()


@pytest.mark.asyncio
async def test_create_workflow_idempotency_definition_failure_rolls_back_atomic_writes(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_engine_factory: SqliteEngineFactory,
) -> None:
    database = _agent_db(sqlite_engine_factory)
    organization = await database.organizations.create_organization(
        organization_name="Test",
        organization_id="o_test",
    )
    save_definition_parameters = database.workflow_params.save_workflow_definition_parameters
    hook_scheduled = False

    async def fail_definition_write(parameters: list[Any]) -> None:
        await save_definition_parameters(parameters)
        raise RuntimeError("definition write failed")

    def record_saved_hook(
        *,
        organization_id: str,
        edited_by: str | None,
        workflow_permanent_id: str,
        workflow: Workflow | None = None,
        version: int | None = None,
        status: WorkflowStatus | None = None,
        actor_user_id: str | None = None,
        created_via: str | None = None,
        previous_definition: WorkflowDefinition | None = None,
        previous_definition_known: bool = False,
    ) -> None:
        nonlocal hook_scheduled
        hook_scheduled = True

    monkeypatch.setattr(database.workflow_params, "save_workflow_definition_parameters", fail_definition_write)
    monkeypatch.setattr(app, "DATABASE", database)
    workflow_service = WorkflowService()
    monkeypatch.setattr(workflow_service, "schedule_workflow_saved_hook", record_saved_hook)
    monkeypatch.setattr(app, "WORKFLOW_SERVICE", workflow_service)

    try:
        with pytest.raises(FailedToCreateWorkflow, match="An unexpected error occurred") as raised:
            await agent_protocol.create_workflow(
                data=WorkflowRequest.model_validate(WORKFLOW_CREATE_PAYLOAD),
                folder_id=None,
                current_org=organization,
                user_id="u_test",
                idempotency_key="write-rollback-key",
            )
        assert "definition write failed" not in str(raised.value)
        assert "definition write failed" in str(raised.value.__cause__)

        async with database.Session() as session:
            workflow_count = await session.scalar(select(func.count()).select_from(WorkflowModel))
            output_parameter_count = await session.scalar(select(func.count()).select_from(OutputParameterModel))
        assert workflow_count == 0
        assert output_parameter_count == 0
        assert hook_scheduled is False
    finally:
        await database.engine.dispose()


@pytest.mark.asyncio
async def test_workflow_save_publishes_no_version_before_its_definition(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_engine_factory: SqliteEngineFactory,
) -> None:
    """An ordinary save must not publish its new version row before the definition fills it.

    The row is inserted empty because the definition is keyed by its ``workflow_id``. While that
    row is the visible latest version, ``GET /workflows/{id}`` serves an empty workflow, a
    concurrent save inherits its settings, and the save precondition rejects valid drafts against
    a version that validation is about to discard.
    """
    database = _agent_db(sqlite_engine_factory)
    organization = await database.organizations.create_organization(
        organization_name="Test",
        organization_id="o_test",
    )
    monkeypatch.setattr(app, "DATABASE", database)
    workflow_service = WorkflowService()
    monkeypatch.setattr(app, "WORKFLOW_SERVICE", workflow_service)

    try:
        request = WorkflowRequest.model_validate(WORKFLOW_CREATE_PAYLOAD).json_definition
        assert request is not None
        saved = await workflow_service.create_workflow_from_request(organization=organization, request=request)

        async def latest_visible_version() -> tuple[int, int]:
            # A separate task gets its own session, so this read sees exactly what a concurrent
            # reader of the live database would — the ambient transaction is task-scoped.
            visible = await workflow_service.get_workflow_by_permanent_id(
                workflow_permanent_id=saved.workflow_permanent_id,
                organization_id=organization.organization_id,
            )
            return visible.version, len(visible.workflow_definition.blocks)

        build_definition = workflow_service.make_workflow_definition
        observed_mid_save: list[tuple[int, int]] = []

        async def observe_then_fail(workflow_id: str, workflow_definition_yaml: Any) -> Any:
            await build_definition(workflow_id, workflow_definition_yaml)
            observed_mid_save.append(await asyncio.create_task(latest_visible_version()))
            raise RuntimeError("definition build failed")

        monkeypatch.setattr(workflow_service, "make_workflow_definition", observe_then_fail)

        with pytest.raises(RuntimeError, match="definition build failed"):
            await workflow_service.create_workflow_from_request(
                organization=organization,
                request=request,
                workflow_permanent_id=saved.workflow_permanent_id,
                expected_version=saved.version,
            )

        assert observed_mid_save == [(saved.version, 1)]
        async with database.Session() as session:
            # Unfiltered: a row committed and then soft-deleted still reserves its version, so this
            # fails if the empty row reached the database at all.
            persisted_versions = (
                await session.scalars(
                    select(WorkflowModel.version).filter_by(workflow_permanent_id=saved.workflow_permanent_id)
                )
            ).all()
            orphan_output_parameters = await session.scalar(
                select(func.count())
                .select_from(OutputParameterModel)
                .where(OutputParameterModel.workflow_id != saved.workflow_id)
            )
        assert sorted(persisted_versions) == [saved.version]
        assert orphan_output_parameters == 0
    finally:
        await database.engine.dispose()


@pytest.mark.asyncio
async def test_nonterminal_finally_validation_rolls_back_before_version_commit(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_engine_factory: SqliteEngineFactory,
) -> None:
    database = _agent_db(sqlite_engine_factory)
    organization = await database.organizations.create_organization(
        organization_name="Test",
        organization_id="o_test",
    )
    monkeypatch.setattr(app, "DATABASE", database)
    workflow_service = WorkflowService()
    monkeypatch.setattr(app, "WORKFLOW_SERVICE", workflow_service)

    transaction_open = False
    validation_transaction_states: list[bool] = []
    saved_hooks: list[dict[str, Any]] = []
    original_version_write_transaction = database.workflows.version_write_transaction
    original_validate = WorkflowDefinition.validate

    @asynccontextmanager
    async def track_version_write_transaction(workflow_permanent_id: str | None = None) -> AsyncIterator[None]:
        nonlocal transaction_open
        async with original_version_write_transaction(workflow_permanent_id):
            transaction_open = True
            try:
                yield
            finally:
                transaction_open = False

    def track_finally_validation(definition: WorkflowDefinition) -> None:
        if definition.finally_block_label:
            validation_transaction_states.append(transaction_open)
        original_validate(definition)

    def record_saved_hook(**kwargs: Any) -> None:
        saved_hooks.append(kwargs)

    monkeypatch.setattr(database.workflows, "version_write_transaction", track_version_write_transaction)
    monkeypatch.setattr(WorkflowDefinition, "validate", track_finally_validation)
    monkeypatch.setattr(workflow_service, "schedule_workflow_saved_hook", record_saved_hook)

    try:
        valid_request = WorkflowRequest.model_validate(WORKFLOW_CREATE_PAYLOAD).json_definition
        assert valid_request is not None
        saved = await workflow_service.create_workflow_from_request(organization=organization, request=valid_request)
        saved_hooks.clear()

        invalid_request = WorkflowRequest.model_validate(
            {
                "json_definition": {
                    "title": "Replay test agent",
                    "workflow_definition": {
                        "version": 2,
                        "parameters": [],
                        "finally_block_label": "cleanup",
                        "blocks": [
                            {"label": "main", "block_type": "task", "url": "https://example.com"},
                            {
                                "label": "cleanup",
                                "block_type": "task",
                                "url": "https://example.com",
                                "next_block_label": "main",
                            },
                        ],
                    },
                }
            }
        ).json_definition
        assert invalid_request is not None

        with pytest.raises(NonTerminalFinallyBlock):
            await workflow_service.create_workflow_from_request(
                organization=organization,
                request=invalid_request,
                workflow_permanent_id=saved.workflow_permanent_id,
                expected_version=saved.version,
            )

        assert validation_transaction_states == [True]
        assert saved_hooks == []
        async with database.Session() as session:
            persisted_versions = (
                await session.scalars(
                    select(WorkflowModel.version).filter_by(workflow_permanent_id=saved.workflow_permanent_id)
                )
            ).all()
        assert persisted_versions == [saved.version]
    finally:
        await database.engine.dispose()


@pytest.mark.asyncio
async def test_failed_workflow_save_does_not_schedule_saved_hook_before_commit(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_engine_factory: SqliteEngineFactory,
) -> None:
    database = _agent_db(sqlite_engine_factory)
    organization = await database.organizations.create_organization(
        organization_name="Test",
        organization_id="o_test",
    )
    monkeypatch.setattr(app, "DATABASE", database)
    workflow_service = WorkflowService()
    monkeypatch.setattr(app, "WORKFLOW_SERVICE", workflow_service)
    saved_hooks: list[dict[str, Any]] = []
    original_update_workflow_definition = workflow_service.update_workflow_definition

    async def update_then_fail(*args: Any, **kwargs: Any) -> Workflow:
        await original_update_workflow_definition(*args, **kwargs)
        raise RuntimeError("simulated failure before transaction commit")

    def record_saved_hook(**kwargs: Any) -> None:
        saved_hooks.append(kwargs)

    monkeypatch.setattr(workflow_service, "update_workflow_definition", update_then_fail)
    monkeypatch.setattr(workflow_service, "schedule_workflow_saved_hook", record_saved_hook)

    try:
        request = WorkflowRequest.model_validate(WORKFLOW_CREATE_PAYLOAD).json_definition
        assert request is not None
        with pytest.raises(RuntimeError, match="before transaction commit"):
            await workflow_service.create_workflow_from_request(organization=organization, request=request)

        assert saved_hooks == []
        async with database.Session() as session:
            workflow_count = await session.scalar(select(func.count()).select_from(WorkflowModel))
        assert workflow_count == 0
    finally:
        await database.engine.dispose()


_MASKED_HEADERS = {"X-Test": "***", "X-New": "***"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("entrypoint", "field_name", "supplied", "expected"),
    [
        ("put", "extra_http_headers", {}, {"X-Test": "stored-value"}),
        ("put", "extra_http_headers", {"value": None}, {}),
        ("put", "extra_http_headers", {"value": {}}, {}),
        ("put", "extra_http_headers", {"value": {"X-New": "new-value"}}, {"X-New": "new-value"}),
        (
            "put",
            "extra_http_headers",
            {"value": {"X-Test": "***", "X-Keep": "v"}},
            {"X-Test": "stored-value", "X-Keep": "v"},
        ),
        ("put", "extra_http_headers", {"value": _MASKED_HEADERS}, 422),
        ("json", "extra_http_headers", {}, {"X-Test": "stored-value"}),
        ("json", "extra_http_headers", {"value": {"X-Test": "***"}}, {"X-Test": "stored-value"}),
        ("json", "extra_http_headers", {"value": _MASKED_HEADERS}, 422),
        ("create", "extra_http_headers", {"value": {**_MASKED_HEADERS, "X-Keep": "v"}}, {"X-Keep": "v"}),
        *[
            (entrypoint, "extra_http_headers", supplied, expected)
            for entrypoint in ("auto_accept", "manual_accept", "legacy_proposal", "manual_accept_updated_headers")
            for supplied, expected in (({}, {"X-Test": "stored-value"}), ({"value": _MASKED_HEADERS}, _MASKED_HEADERS))
        ],
        ("put", "cdp_connect_headers", {}, {"X-Test": "stored-value"}),
        ("put", "cdp_connect_headers", {"value": _MASKED_HEADERS}, {"X-Test": "stored-value"}),
        ("json", "cdp_connect_headers", {"value": None}, {}),
        ("put", "proxy_location", {}, {"url": "http://proxy.example.test:8080"}),
        ("put", "proxy_location", {"value": None}, None),
        ("put", "proxy_location", {"value": "RESIDENTIAL"}, "RESIDENTIAL"),
        ("json", "totp_identifier", {}, "stored-identifier"),
        ("put", "totp_verification_url", {}, "https://example.test/stored-totp"),
        ("json", "totp_verification_url", {"value": None}, None),
        ("put", "webhook_callback_url", {}, "https://example.test/stored-hook"),
        ("json", "webhook_callback_url", {"value": "https://example.test/new-hook"}, "https://example.test/new-hook"),
    ],
)
async def test_workflow_setting_presence_preserves_persisted_values(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_engine_factory: SqliteEngineFactory,
    entrypoint: str,
    field_name: str,
    supplied: dict[str, Any],
    expected: Any,
) -> None:
    async with idempotency_lab(monkeypatch, sqlite_engine_factory) as lab:
        stored = await lab.database.workflows.create_workflow(
            title="Header test",
            workflow_definition={"parameters": [], "blocks": []},
            organization_id=lab.organization.organization_id,
            extra_http_headers={"X-Test": "stored-value"},
            cdp_connect_headers={"X-Test": "stored-value"},
            totp_identifier="stored-identifier",
            totp_verification_url="https://example.test/stored-totp",
            webhook_callback_url="https://example.test/stored-hook",
            proxy_location={"url": "http://proxy.example.test:8080"},
        )
        definition = {
            "title": "Edited workflow",
            "workflow_definition": {"parameters": [], "blocks": []},
            **({field_name: supplied["value"]} if supplied else {}),
        }
        document = yaml.safe_dump(definition)
        if entrypoint in {"put", "json", "create"}:
            if entrypoint == "create":
                response = await lab.client.post("/v1/workflows", json={"json_definition": definition})
            elif entrypoint == "put":
                response = await lab.client.put(
                    f"/api/v1/workflows/{stored.workflow_permanent_id}",
                    content=document,
                    headers={"Content-Type": "application/x-yaml"},
                )
            else:
                response = await lab.client.post(
                    f"/v1/workflows/{stored.workflow_permanent_id}",
                    json={"json_definition": definition},
                )
            if expected == 422:
                assert response.status_code == 422, response.text
                assert "X-New" in response.text and "stored-value" not in response.text
                latest = await lab.database.workflows.get_workflow_by_permanent_id(
                    workflow_permanent_id=stored.workflow_permanent_id,
                    organization_id=lab.organization.organization_id,
                )
                assert latest is not None and latest.extra_http_headers == {"X-Test": "stored-value"}
                return
            assert response.status_code == 200, response.text
            saved_id = response.json()["workflow_id"]
        else:
            if field_name == "extra_http_headers" and supplied.get("value") == {"X-Test": "***", "X-New": "***"}:
                expected = {"X-Test": "stored-value"}
            staged = await _process_workflow_yaml(
                workflow_id=stored.workflow_id,
                workflow_permanent_id=stored.workflow_permanent_id,
                organization_id=lab.organization.organization_id,
                workflow_yaml=document,
            )
            if entrypoint == "auto_accept":
                await _commit_staged_workflow(
                    organization_id=lab.organization.organization_id,
                    workflow_id=stored.workflow_id,
                    workflow_permanent_id=stored.workflow_permanent_id,
                    staged_workflow=staged,
                )
                saved_id = stored.workflow_id
            else:
                proposal = staged.model_dump(mode="json")
                if entrypoint == "legacy_proposal":
                    proposal[field_name] = None
                proposal["_copilot_yaml"] = document
                chat = await lab.database.workflow_params.create_ember_chat(
                    organization_id=lab.organization.organization_id,
                    workflow_permanent_id=stored.workflow_permanent_id,
                )
                await lab.database.workflow_params.update_ember_chat(
                    organization_id=lab.organization.organization_id,
                    workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
                    proposed_workflow=proposal,
                )
                if entrypoint == "manual_accept_updated_headers":
                    await lab.database.workflows.update_workflow(
                        workflow_id=stored.workflow_id,
                        organization_id=lab.organization.organization_id,
                        extra_http_headers={"X-Test": "updated-value"},
                    )
                    if field_name == "extra_http_headers" and (
                        not supplied or supplied.get("value") == {"X-Test": "***", "X-New": "***"}
                    ):
                        assert staged.extra_http_headers == {"X-Test": "stored-value"}
                        expected = {"X-Test": "updated-value"}
                saved = await ember_apply_proposed_workflow(
                    EmberApplyProposedWorkflowRequest(workflow_copilot_chat_id=chat.workflow_copilot_chat_id),
                    lab.organization,
                )
                saved_id = saved.workflow_id
        persisted = await lab.database.workflows.get_workflow(
            workflow_id=saved_id, organization_id=lab.organization.organization_id
        )
        assert persisted is not None
        assert getattr(persisted, field_name) == expected


@pytest.mark.asyncio
async def test_each_surface_stamps_the_build_source_of_the_version_it_writes(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_engine_factory: SqliteEngineFactory,
) -> None:
    async with idempotency_lab(monkeypatch, sqlite_engine_factory) as lab:

        async def build_source_of(workflow_id: str) -> str | None:
            persisted = await lab.database.workflows.get_workflow(
                workflow_id=workflow_id, organization_id=lab.organization.organization_id
            )
            assert persisted is not None
            return persisted.build_source

        created = await lab.client.post(
            "/v1/agents", headers={"x-user-agent": "skyvern-mcp"}, json=WORKFLOW_CREATE_PAYLOAD
        )
        assert created.status_code == 200, created.text
        assert created.json()["build_source"] == "mcp"
        workflow_permanent_id = created.json()["workflow_permanent_id"]

        definition = WORKFLOW_CREATE_PAYLOAD["json_definition"]
        ui_save = await lab.client.put(
            f"/api/v1/workflows/{workflow_permanent_id}",
            content=yaml.safe_dump(definition),
            headers={"Content-Type": "application/x-yaml", "x-user-agent": "skyvern-ui"},
        )
        cli_save = await lab.client.post(
            f"/v1/workflows/{workflow_permanent_id}",
            headers={"x-user-agent": "skyvern-cli"},
            json={"json_definition": definition},
        )
        api_save = await lab.client.post(f"/v1/workflows/{workflow_permanent_id}", json={"json_definition": definition})
        assert ui_save.status_code == 200 and cli_save.status_code == 200 and api_save.status_code == 200
        assert await build_source_of(ui_save.json()["workflow_id"]) == "ui"
        assert await build_source_of(cli_save.json()["workflow_id"]) == "cli"
        api_version = Workflow.model_validate(api_save.json())
        assert await build_source_of(api_version.workflow_id) == "api"

        staged = await _process_workflow_yaml(
            workflow_id=api_version.workflow_id,
            workflow_permanent_id=workflow_permanent_id,
            organization_id=lab.organization.organization_id,
            workflow_yaml=yaml.safe_dump(definition),
        )
        await _commit_staged_workflow(
            organization_id=lab.organization.organization_id,
            workflow_id=api_version.workflow_id,
            workflow_permanent_id=workflow_permanent_id,
            staged_workflow=staged,
        )
        assert await build_source_of(api_version.workflow_id) == "copilot"
        versions = await lab.client.get(f"/v1/workflows/{workflow_permanent_id}/versions")
        assert versions.status_code == 200, versions.text
        assert "copilot" in {version["build_source"] for version in versions.json()}

        # A rolled-back copilot turn must not leave its stamp on the version the API caller wrote.
        await _restore_workflow_definition(api_version, lab.organization.organization_id)
        assert await build_source_of(api_version.workflow_id) == "api"


def _stored_workflow_with_forward_reference() -> Workflow:
    now = datetime.now(UTC)
    outputs = [
        OutputParameter(
            output_parameter_id=f"op_{label}",
            workflow_id="w_saved",
            key=f"{label}_output",
            created_at=now,
            modified_at=now,
        )
        for label in ("first", "second")
    ]
    goals = ("Check {{ second_output }}", "Open the page")
    blocks = [
        NavigationBlock(label=label, output_parameter=output, navigation_goal=goal)
        for label, output, goal in zip(("first", "second"), outputs, goals)
    ]
    return Workflow(
        workflow_id="w_saved",
        organization_id="o_test",
        title="Saved workflow",
        workflow_permanent_id="wpid_saved",
        version=1,
        is_saved_task=False,
        workflow_definition=WorkflowDefinition(parameters=outputs, blocks=blocks),
        created_at=now,
        modified_at=now,
    )


@pytest.mark.asyncio
async def test_saved_workflow_validate_is_served_on_the_api_v1_prefix_the_ui_calls(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_engine_factory: SqliteEngineFactory,
) -> None:
    stored = _stored_workflow_with_forward_reference()
    async with idempotency_lab(monkeypatch, sqlite_engine_factory) as lab:

        async def get_stored(**_: object) -> Workflow:
            return stored

        real_app = create_api_app()
        monkeypatch.setattr(app.WORKFLOW_SERVICE, "get_workflow_by_permanent_id", get_stored)
        real_app.dependency_overrides[org_auth_service.get_current_org] = lambda: lab.organization
        real_app.dependency_overrides[org_auth_service.get_current_user_id_or_none] = lambda: "u_test"
        transport = httpx.ASGITransport(app=real_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post("/api/v1/workflows/wpid_saved/validate")

    assert response.status_code == 200
    assert [problem["code"] for problem in response.json()["problems"]] == ["forward_reference"]


@pytest.mark.asyncio
@pytest.mark.parametrize("body", ["webapps/v1/workflows", "${772055+272300}", "42", "- a\n- b", "null"])
async def test_workflow_create_rejects_yaml_that_is_not_a_mapping_with_422(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_engine_factory: SqliteEngineFactory,
    body: str,
) -> None:
    async with idempotency_lab(monkeypatch, sqlite_engine_factory) as lab:
        legacy = await lab.client.post("/api/v1/workflows", content=body, headers={"Content-Type": "text/plain"})
        shared = await lab.client.post("/v1/workflows", json={"yaml_definition": body})
        update = await lab.client.post("/v1/workflows/wpid_missing", json={"yaml_definition": body})

    assert [legacy.status_code, shared.status_code, update.status_code] == [422, 422, 422]
    assert "mapping" in legacy.json()["detail"]


def _validation_request(body: bytes) -> Request:
    async def receive() -> dict[str, object]:
        return {"type": "http.request", "body": body, "more_body": False}

    return Request({"type": "http", "method": "POST", "path": "/", "headers": []}, receive)


@pytest.mark.asyncio
async def test_workflow_validation_rejects_oversized_body_before_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        agent_protocol,
        "validate_workflow_definition",
        lambda _: pytest.fail("oversized request reached workflow validation"),
    )

    with pytest.raises(HTTPException) as exc:
        await agent_protocol._validate_workflow_draft(
            _validation_request(b" " * (agent_protocol.MAX_WORKFLOW_VALIDATION_DRAFT_BYTES + 1))
        )

    assert exc.value.status_code == 413


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", ["depth", "block_count"])
async def test_workflow_validation_returns_complexity_limit_as_workflow_problem(
    limit: str,
    monkeypatch: pytest.MonkeyPatch,
    sqlite_engine_factory: SqliteEngineFactory,
) -> None:
    if limit == "depth":
        blocks: list[dict[str, object]] = [{"block_type": "navigation", "label": "step"}]
        for depth in range(MAX_WORKFLOW_VALIDATION_LOOP_DEPTH + 1):
            blocks = [{"block_type": "navigation", "label": f"step_{depth}", "loop_blocks": blocks}]
    else:
        blocks = [
            {"block_type": "navigation", "label": f"step_{index}"}
            for index in range(MAX_WORKFLOW_VALIDATION_BLOCK_COUNT + 1)
        ]

    async with idempotency_lab(monkeypatch, sqlite_engine_factory) as lab:
        response = await lab.validate({"workflow_definition": {"blocks": blocks}})

    assert response.status_code == 200
    assert response.json()["valid"] is False
    assert response.json()["problems"] == [
        {
            "block_label": None,
            "path": "workflow_definition",
            "field": None,
            "code": "validation_limit",
            "severity": "error",
            "message": (
                "Workflow validation supports nested block lists up to 6 levels."
                if limit == "depth"
                else "Workflow validation supports at most 500 blocks."
            ),
        }
    ]


@pytest.mark.asyncio
async def test_saved_workflow_validation_maps_complexity_limit_to_422(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(agent_protocol, "_enforce_folder_access", AsyncMock())
    monkeypatch.setattr(app.WORKFLOW_SERVICE, "get_workflow_by_permanent_id", AsyncMock(return_value=object()))
    monkeypatch.setattr(
        agent_protocol,
        "validate_stored_workflow",
        MagicMock(side_effect=WorkflowValidationTooComplex("too complex")),
    )

    with pytest.raises(HTTPException) as exc:
        await agent_protocol.validate_saved_workflow(
            "wpid_test",
            SimpleNamespace(organization_id="org_test"),
        )

    assert exc.value.status_code == 422

"""Regression tests for the ``update_workflow`` route's error handling.

A ``POST /v1/workflows/{workflow_id}`` body carrying neither ``yaml_definition`` nor
``json_definition`` is a client error and must return 422. The inline ``HTTPException(422)``
used to be swallowed by the handler's catch-all ``except Exception`` and re-wrapped as a 500
(``FailedToUpdateWorkflow``), tripping the production zero-threshold 5xx monitor.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from skyvern.exceptions import SkyvernHTTPException
from skyvern.forge.sdk.db.repositories.workflows import WorkflowCreationLockTimeout
from skyvern.forge.sdk.schemas.organizations import Organization
from skyvern.forge.sdk.services import org_auth_service
from skyvern.forge.sdk.workflow.models.block import FileDownloadBlock
from skyvern.forge.sdk.workflow.models.parameter import OutputParameter
from skyvern.forge.sdk.workflow.models.workflow import Workflow, WorkflowDefinition
from skyvern.schemas.runs import RunEngine
from tests.unit.shared_route_app import shared_route_app

ORG_ID = "o_test"


def _make_org() -> Organization:
    now = dt.datetime.now(dt.UTC)
    return Organization(
        organization_id=ORG_ID,
        organization_name="Test Org",
        created_at=now,
        modified_at=now,
    )


@pytest.fixture(scope="module")
def client() -> Iterator[TestClient]:
    with pytest.MonkeyPatch.context() as module_patches:
        app = shared_route_app(module_patches)

        # Mirror api_app.py so a raised SkyvernHTTPException renders as its own status code
        # (e.g. the pre-fix FailedToUpdateWorkflow would render as 500 here, not be re-raised).
        @app.exception_handler(SkyvernHTTPException)
        async def _handle_skyvern_http_exception(request: Request, exc: SkyvernHTTPException) -> JSONResponse:
            return JSONResponse(status_code=exc.status_code, content={"detail": exc.message})

        app.dependency_overrides[org_auth_service.get_current_org] = _make_org
        app.dependency_overrides[org_auth_service.get_current_user_id_or_none] = lambda: None

        yield TestClient(app)


def test_update_workflow_without_definition_returns_422(client: TestClient) -> None:
    resp = client.post("/v1/workflows/wpid_test", json={})

    assert resp.status_code == 422, resp.text
    assert "json" in resp.json()["detail"].lower()

    aliases = [
        "title: t",
        "workflow_definition:",
        "  parameters: []",
        "  seed: &seed",
        "    - block_type: task",
        "      label: shared",
    ]
    previous = "seed"
    for index in range(8):
        current = f"level_{index}"
        aliases.extend(
            (
                f"  {current}: &{current}",
                "    - block_type: for_loop",
                f"      label: {current}_left",
                f"      loop_blocks: *{previous}",
                "    - block_type: for_loop",
                f"      label: {current}_right",
                f"      loop_blocks: *{previous}",
            )
        )
        previous = current
    aliases.append(f"  blocks: *{previous}")
    mock_app = MagicMock()
    mock_app.EXPERIMENTATION_PROVIDER = None
    with (
        patch("skyvern.forge.sdk.routes.agent_protocol.app", mock_app),
        patch("skyvern.forge.sdk.routes.agent_protocol.analytics.capture", lambda *_: None),
    ):
        limited = client.post("/v1/workflows/wpid_test", json={"yaml_definition": "\n".join(aliases)})
        profile_limited = client.post(
            "/v1/workflows/wpid_test",
            json={
                "json_definition": {
                    "title": "t",
                    "browser_profile_key": "{{ " + "(" * 1_500 + "a" + ")" * 1_500 + " }}",
                    "workflow_definition": {"parameters": [], "blocks": []},
                }
            },
        )
        legacy_limited = client.post(
            "/api/v1/workflows",
            content=(
                "title: t\n"
                "browser_profile_key: \"{{ 'x' * 2 }}\"\n"
                "workflow_definition:\n"
                "  parameters: []\n"
                "  blocks: []\n"
            ),
            headers={"Content-Type": "application/x-yaml"},
        )
        legacy_malformed = client.post(
            "/api/v1/workflows",
            content=('title: t\nsequential_key: "{{ account"\nworkflow_definition:\n  parameters: []\n  blocks: []\n'),
            headers={"Content-Type": "application/x-yaml"},
        )
        legacy_non_mapping = client.put(
            "/api/v1/workflows/wpid_test",
            content="- not\n- a mapping\n",
            headers={"Content-Type": "application/x-yaml"},
        )

    assert limited.status_code == 422, limited.text
    assert "10000 graph visits" in limited.text
    assert profile_limited.status_code == 422, profile_limited.text
    assert "nesting is too deep" in profile_limited.text
    assert legacy_limited.status_code == 422, legacy_limited.text
    assert "name, item, and attribute lookups" in legacy_limited.text
    assert legacy_malformed.status_code == 422, legacy_malformed.text
    assert "valid workflow identity template" in legacy_malformed.text
    assert legacy_non_mapping.status_code == 422, legacy_non_mapping.text
    assert "must be a mapping" in legacy_non_mapping.text


@pytest.mark.parametrize("legacy", [False, True], ids=["current", "legacy"])
@pytest.mark.parametrize(
    ("error", "status"),
    [
        (WorkflowCreationLockTimeout(), 409),
        (RuntimeError('relation "workflows" does not exist'), 500),
    ],
)
def test_workflow_save_errors(client: TestClient, legacy: bool, error: Exception, status: int) -> None:
    mock_app = MagicMock()
    mock_app.WORKFLOW_SERVICE.create_workflow_from_request = AsyncMock(side_effect=error)
    yaml_definition = "title: t\nworkflow_definition:\n  parameters: []\n  blocks: []\n"
    with (
        patch("skyvern.forge.sdk.routes.agent_protocol.app", mock_app),
        patch("skyvern.forge.sdk.routes.agent_protocol._authorize_definition_references", AsyncMock()),
        patch("skyvern.forge.sdk.routes.agent_protocol.analytics.capture", lambda *_: None),
    ):
        if legacy:
            response = client.put(
                "/api/v1/workflows/wpid_test",
                content=yaml_definition,
                headers={"Content-Type": "application/x-yaml"},
            )
        else:
            response = client.post("/v1/workflows/wpid_test", json={"yaml_definition": yaml_definition})

    assert response.status_code == status, response.text
    detail = response.json()["detail"]
    if status == 409:
        assert "retry" in detail.lower()
    else:
        assert "An unexpected error occurred" in detail
        assert str(error) not in detail
        assert "RuntimeError" not in detail
    mock_app.WORKFLOW_SERVICE.create_workflow_from_request.assert_awaited_once()


def _stored_workflow() -> Workflow:
    now = dt.datetime.now(dt.UTC)
    return Workflow(
        workflow_id="w_test",
        organization_id=ORG_ID,
        title="t",
        workflow_permanent_id="wpid_test",
        version=1,
        is_saved_task=False,
        workflow_definition=WorkflowDefinition(parameters=[], blocks=[]),
        created_at=now,
        modified_at=now,
    )


def test_workflow_detail_masks_inline_secrets_without_mutating_stored_workflow(client: TestClient) -> None:
    now = dt.datetime.now(dt.UTC)
    output = OutputParameter(
        output_parameter_id="op_download",
        workflow_id="w_test",
        key="download_output",
        created_at=now,
        modified_at=now,
    )
    private_key = "synthetic-private-key-for-api-read"
    workflow = Workflow(
        workflow_id="w_test",
        organization_id=ORG_ID,
        title="t",
        workflow_permanent_id="wpid_test",
        version=1,
        is_saved_task=False,
        workflow_definition=WorkflowDefinition(
            parameters=[output],
            blocks=[
                FileDownloadBlock(
                    label="download",
                    output_parameter=output,
                    sftp_private_key=private_key,
                    sftp_password="synthetic-password-for-api-read",
                    sftp_host_key="public-host-key",
                )
            ],
        ),
        created_at=now,
        modified_at=now,
    )
    mock_app = MagicMock()
    mock_app.WORKFLOW_SERVICE.get_workflow_by_permanent_id = AsyncMock(return_value=workflow)
    mock_app.DATABASE.workflows.is_ember_authored = AsyncMock(return_value=False)
    # A failed creator read must not take the agent page down; the key is omitted so the server decides deletes.
    mock_app.DATABASE.workflows.get_workflow_original_creators = AsyncMock(side_effect=RuntimeError("db down"))
    with (
        patch("skyvern.forge.sdk.routes.agent_protocol.app", mock_app),
        patch("skyvern.forge.sdk.routes.agent_protocol.effective_default_engine", AsyncMock(return_value=None)),
    ):
        response = client.get("/v1/workflows/wpid_test")

    assert response.status_code == 200, response.text
    assert "original_created_by" not in response.json()
    visible_block = response.json()["workflow_definition"]["blocks"][0]
    assert visible_block["sftp_private_key"] == "[REDACTED]"
    assert visible_block["sftp_password"] == "[REDACTED]"
    assert visible_block["sftp_host_key"] == "public-host-key"
    assert workflow.workflow_definition.blocks[0].sftp_private_key == private_key


@pytest.mark.parametrize("computed", [None, RunEngine.skyvern_v3])
def test_only_the_detail_get_carries_the_effective_default_engine(
    client: TestClient, computed: RunEngine | None
) -> None:
    # A null means routing decides the engine, so a response that never computed it must omit the key.
    mock_app = MagicMock()
    mock_app.WORKFLOW_SERVICE.get_workflow_by_permanent_id = AsyncMock(return_value=_stored_workflow())
    mock_app.WORKFLOW_SERVICE.get_workflow_versions_by_permanent_id = AsyncMock(return_value=[_stored_workflow()])
    mock_app.WORKFLOW_SERVICE.create_workflow_from_request = AsyncMock(return_value=(_stored_workflow(), ()))
    mock_app.WORKFLOW_SERVICE.get_workflows_by_organization_id = AsyncMock(return_value=[_stored_workflow()])
    mock_app.DATABASE.workflows.is_ember_authored = AsyncMock(return_value=False)
    mock_app.DATABASE.workflows.get_workflow_original_creators = AsyncMock(
        return_value={"wpid_other": "user_other", "wpid_test": "user_creator"}
    )
    mock_app.AGENT_FUNCTION.on_workflow_updated_by_user = AsyncMock()
    mock_app.AGENT_FUNCTION.record_audit_event = AsyncMock()
    mock_app.AGENT_FUNCTION.enforce_folder_access_for_references = AsyncMock()
    with (
        patch("skyvern.forge.sdk.routes.agent_protocol.app", mock_app),
        patch("skyvern.forge.sdk.routes.agent_protocol.effective_default_engine", AsyncMock(return_value=computed)),
    ):
        detail = client.get("/v1/workflows/wpid_test")
        versions = client.get("/v1/workflows/wpid_test/versions")
        listed = client.get("/v1/workflows")
        saved = client.post(
            "/v1/workflows/wpid_test",
            json={"yaml_definition": "title: t\nworkflow_definition:\n  parameters: []\n  blocks: []\n"},
        )

    assert detail.status_code == 200, detail.text
    assert detail.json()["effective_default_engine"] == (computed and computed.value)
    assert detail.json()["original_created_by"] == "user_creator"
    assert versions.status_code == 200, versions.text
    assert "effective_default_engine" not in versions.json()[0]
    assert "original_created_by" not in versions.json()[0]
    assert listed.status_code == 200, listed.text
    assert "effective_default_engine" not in listed.json()[0]
    assert saved.status_code == 200, saved.text
    assert "effective_default_engine" not in saved.json()
    assert "original_created_by" not in saved.json()

"""Regression tests for ``InvalidWaitBlockTime`` (SKY-14616).

An out-of-range wait block is client input, but the exception subclassed plain
``SkyvernException``, so both HTTP entry paths reported it as a 5xx. These assert the status
code rather than that something raised: ``pytest.raises(InvalidWaitBlockTime)`` alone passes
against the unfixed code, because which class is raised is the entire defect.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi import Request
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from skyvern.exceptions import SkyvernHTTPException
from skyvern.forge import app as forge_app
from skyvern.forge.sdk.schemas.organizations import Organization
from skyvern.forge.sdk.services import org_auth_service
from skyvern.forge.sdk.workflow.workflow_definition_converter import convert_workflow_definition
from tests.unit.shared_route_app import shared_route_app

ORG_ID = "o_test"
BLOCK_LABEL = "let_page_settle"

# The copilot route validates the string as a bare WorkflowDefinitionYAML, not a create request.
WAIT_BLOCK_YAML = """
parameters: []
blocks:
  - block_type: wait
    label: let_page_settle
    wait_sec: 0
"""


def _make_org() -> Organization:
    now = dt.datetime.now(dt.timezone.utc)
    return Organization(
        organization_id=ORG_ID,
        organization_name="Test Org",
        created_at=now,
        modified_at=now,
    )


class _ConvertOnlyWorkflowService:
    """Stands in for the DB round trips the create route makes before conversion, so the real
    converter still raises and the assertion stays on the route's own dispatch."""

    async def create_workflow_from_request(self, *, organization: Any, request: Any, **kwargs: Any) -> Any:
        convert_workflow_definition(request.workflow_definition, workflow_id="wf_test")
        raise AssertionError("conversion was expected to reject the wait block")


@pytest.fixture(scope="module")
def client() -> Iterator[TestClient]:
    with pytest.MonkeyPatch.context() as module_patches:
        app = shared_route_app(module_patches)

        # Mirror api_app.py, so a SkyvernHTTPException renders as its own status code. Without this
        # the pre-fix FailedToCreateWorkflow would surface as an unhandled error rather than its 500.
        @app.exception_handler(SkyvernHTTPException)
        async def _handle_skyvern_http_exception(request: Request, exc: SkyvernHTTPException) -> JSONResponse:
            return JSONResponse(status_code=exc.status_code, content={"detail": exc.message})

        app.dependency_overrides[org_auth_service.get_current_org] = _make_org
        app.dependency_overrides[org_auth_service.get_current_user_id_or_none] = lambda: None

        yield TestClient(app)


def test_create_workflow_route_returns_422(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(forge_app, "WORKFLOW_SERVICE", _ConvertOnlyWorkflowService())

    resp = client.post(
        "/v1/workflows",
        json={
            "json_definition": {
                "title": "Wait block regression",
                "workflow_definition": {
                    "parameters": [],
                    "blocks": [{"block_type": "wait", "label": BLOCK_LABEL, "wait_sec": 0}],
                },
            }
        },
    )

    assert resp.status_code == 422, resp.text
    assert BLOCK_LABEL in resp.json()["detail"]


def test_ember_convert_yaml_route_returns_400(client: TestClient) -> None:
    resp = client.post(
        "/v1/workflow/copilot/convert-yaml-to-blocks",
        json={"workflow_definition_yaml": WAIT_BLOCK_YAML, "workflow_id": "wf_test"},
    )

    assert resp.status_code == 400, resp.text
    assert BLOCK_LABEL in resp.json()["detail"]

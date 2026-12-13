"""Tests for refresh-on-read of block output downloaded_files (SKY-8861 follow-up).

When a task block completes, ``TaskOutput.from_task`` snapshots the current
``downloaded_files`` URL list into the persisted block output. If the URL
captured at execution time was a legacy presigned S3 URL (because the
artifact row didn't exist yet, or the run pre-dates SKY-8861), the API
fetch would otherwise serve that stale URL.

This change persists ``downloaded_file_artifact_ids`` alongside the URLs
and rebuilds ``downloaded_files`` / ``downloaded_file_urls`` from those
IDs on every workflow-run-status response.
"""

from __future__ import annotations

import copy
from contextlib import nullcontext
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import quote, urlsplit

import httpx
import pytest
from botocore.exceptions import ClientError
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncEngine

from skyvern.config import settings
from skyvern.forge import app
from skyvern.forge.request_logging import RequestLoggingMiddleware, set_request_principal
from skyvern.forge.sdk.artifact.manager import ArtifactManager
from skyvern.forge.sdk.artifact.models import Artifact, ArtifactType
from skyvern.forge.sdk.artifact.signing import (
    S3ArtifactFallback,
    decode_s3_artifact_fallback,
    parse_artifact_content_url,
    parse_keyring,
    sign_artifact_url,
    sign_s3_artifact_fallback_url,
    verify_artifact_signature,
)
from skyvern.forge.sdk.artifact.storage.s3 import S3Storage
from skyvern.forge.sdk.db.agent_db import AgentDB
from skyvern.forge.sdk.db.models import ArtifactModel, TaskV2Model, WorkflowRunBlockModel
from skyvern.forge.sdk.routes import agent_protocol
from skyvern.forge.sdk.schemas.files import FileInfo
from skyvern.forge.sdk.schemas.tasks import TaskOutput, TaskStatus
from skyvern.forge.sdk.schemas.workflow_runs import WorkflowRunBlock
from skyvern.forge.sdk.services.browser_session_artifacts import (
    browser_session_artifact_read,
    browser_session_artifact_system_read,
)
from skyvern.forge.sdk.services.request_principal import AuthKind, RequestPrincipal
from skyvern.forge.sdk.workflow.models.workflow import (
    Workflow,
    WorkflowDefinition,
    WorkflowRun,
    WorkflowRunOutputParameter,
    WorkflowRunStatus,
)
from skyvern.forge.sdk.workflow.service import WorkflowService
from skyvern.schemas.workflows import BlockType
from tests.unit.shared_route_app import shared_route_app


def _make_artifact(
    artifact_id: str,
    uri: str,
    checksum: str | None = "sha-x",
    artifact_type: ArtifactType = ArtifactType.DOWNLOAD,
) -> Artifact:
    return Artifact(
        artifact_id=artifact_id,
        artifact_type=artifact_type,
        uri=uri,
        organization_id="o_1",
        run_id="wr_1",
        checksum=checksum,
        created_at="2026-04-25T00:00:00Z",
        modified_at="2026-04-25T00:00:00Z",
    )


def test_task_output_carries_artifact_ids_through():
    """``TaskOutput.from_task`` extracts artifact_ids from the FileInfo list so
    they survive into the persisted block output."""
    from skyvern.forge.sdk.schemas.tasks import TaskOutput, TaskStatus

    task = MagicMock()
    task.task_id = "tsk_1"
    task.status = TaskStatus.completed
    task.extracted_information = None
    task.failure_reason = None
    task.errors = []
    task.failure_category = None

    files = [
        FileInfo(
            url="https://api.skyvern.com/v1/artifacts/a_1/content?sig=x",
            checksum="sha-1",
            filename="invoice.pdf",
            artifact_id="a_1",
        ),
        FileInfo(
            url="https://api.skyvern.com/v1/artifacts/a_2/content?sig=y",
            checksum="sha-2",
            filename="report.pdf",
            artifact_id="a_2",
        ),
    ]
    output = TaskOutput.from_task(task, downloaded_files=files)

    assert output.downloaded_file_artifact_ids == ["a_1", "a_2"]
    assert output.downloaded_file_urls == [
        "https://api.skyvern.com/v1/artifacts/a_1/content?sig=x",
        "https://api.skyvern.com/v1/artifacts/a_2/content?sig=y",
    ]


def test_task_output_artifact_ids_none_when_files_lack_artifact_id():
    """Legacy FileInfo without artifact_id (older code path or non-DB path) leaves
    ``downloaded_file_artifact_ids`` None — refresh-on-read becomes a no-op for
    these snapshots and the stored URLs are served as-is."""
    from skyvern.forge.sdk.schemas.tasks import TaskOutput, TaskStatus

    task = MagicMock()
    task.task_id = "tsk_1"
    task.status = TaskStatus.completed
    task.extracted_information = None
    task.failure_reason = None
    task.errors = []
    task.failure_category = None

    files = [
        FileInfo(
            url="https://skyvern-uploads.s3.amazonaws.com/.../legacy.pdf?sig=x",
            checksum="sha-1",
            filename="legacy.pdf",
            artifact_id=None,
        ),
    ]
    output = TaskOutput.from_task(task, downloaded_files=files)

    assert output.downloaded_file_artifact_ids is None
    # URL list still populated for backward compat consumers.
    assert output.downloaded_file_urls == [
        "https://skyvern-uploads.s3.amazonaws.com/.../legacy.pdf?sig=x",
    ]


@pytest.mark.asyncio
async def test_refresh_rebuilds_downloaded_files_from_artifact_ids():
    """The refresh walker rebuilds ``downloaded_files`` and ``downloaded_file_urls``
    from ``downloaded_file_artifact_ids`` so a presigned-URL snapshot becomes a
    short signed artifact URL on every API fetch."""
    from skyvern.forge.sdk.workflow.service import WorkflowService

    persisted_block_output = {
        "task_id": "tsk_1",
        "task_screenshot_artifact_ids": [],
        "workflow_screenshot_artifact_ids": [],
        "downloaded_file_artifact_ids": ["a_1"],
        "downloaded_files": [
            {
                "url": "https://skyvern-uploads.s3.amazonaws.com/.../stale.pdf?sig=expired",
                "checksum": "sha-1",
                "filename": "stale.pdf",
                "modified_at": "2026-04-23T00:00:00Z",
            }
        ],
        "downloaded_file_urls": [
            "https://skyvern-uploads.s3.amazonaws.com/.../stale.pdf?sig=expired",
        ],
    }

    fresh_artifact = _make_artifact("a_1", "s3://skyvern-uploads/downloads/local/o_1/wr_1/stale.pdf", checksum="sha-1")
    fresh_url = "https://api.skyvern.com/v1/artifacts/a_1/content?expiry=fresh&kid=k&sig=s"

    with (
        patch(
            "skyvern.forge.sdk.workflow.service.app.DATABASE.artifacts.get_artifacts_by_ids",
            new=AsyncMock(return_value=[fresh_artifact]),
        ),
        patch(
            "skyvern.forge.sdk.workflow.service.app.ARTIFACT_MANAGER.resolve_artifact_url_expiry_seconds",
            new=AsyncMock(return_value=3600),
        ),
        patch(
            "skyvern.forge.sdk.workflow.service.app.ARTIFACT_MANAGER.resolve_share_url",
            new=AsyncMock(return_value=fresh_url),
        ),
    ):
        service = WorkflowService()
        refreshed = await service._refresh_output_urls(
            persisted_block_output, organization_id="o_1", workflow_run_id="wr_1"
        )

    assert refreshed["downloaded_files"][0]["url"] == fresh_url
    assert refreshed["downloaded_file_urls"] == [fresh_url]
    # checksum from the artifact row is preserved.
    assert refreshed["downloaded_files"][0]["checksum"] == "sha-1"


def test_collect_artifact_ids_multi_block():
    """_collect_artifact_ids gathers every screenshot and download ID from a
    nested multi-block output tree in a single sync pass."""
    from skyvern.forge.sdk.workflow.service import WorkflowService

    # Simulate two blocks nested under different output parameter keys.
    tree = {
        "block_output_1": {
            "task_screenshot_artifact_ids": ["s_1", "s_2"],
            "workflow_screenshot_artifact_ids": ["ws_1"],
            "downloaded_file_artifact_ids": ["d_1"],
        },
        "block_output_2": {
            "task_screenshot_artifact_ids": ["s_3"],
            "workflow_screenshot_artifact_ids": [],
            "downloaded_file_artifact_ids": ["d_2", "d_3"],
        },
        "extracted_information": ["some", "non-artifact", "data"],
    }

    screenshot_ids, download_ids = WorkflowService._collect_artifact_ids(tree)

    assert screenshot_ids == ["s_1", "s_2", "ws_1", "s_3"]
    assert download_ids == ["d_1", "d_2", "d_3"]


class _Mapping(dict):
    pass


class _Sequence(list):
    pass


def test_collect_artifact_ids_keeps_order_duplicates_and_container_semantics():
    from skyvern.forge.sdk.workflow.service import WorkflowService

    shared = {"task_screenshot_artifact_ids": ["s_shared"], "downloaded_file_artifact_ids": ["d_shared"]}
    tree = _Mapping(
        first=_Sequence([shared, 7, None, "text", 1.5, True, {"nested": _Sequence([shared])}]),
        # A marker dict stops the descent even when its id lists are empty or None.
        marker_without_ids={
            "task_screenshot_artifact_ids": None,
            "workflow_screenshot_artifact_ids": [],
            "child": {"task_screenshot_artifact_ids": ["s_hidden"]},
        },
        # Download ids alone do not make a marker; the walk keeps descending.
        downloads_only={
            "downloaded_file_artifact_ids": ["d_ignored"],
            "child": {"workflow_screenshot_artifact_ids": ["ws_1"]},
        },
        # Only dict and list containers are walked.
        tuple_leaf=({"task_screenshot_artifact_ids": ["s_in_tuple"]},),
        set_leaf=frozenset({"s_in_set"}),
        # Values are extended as stored, not normalized.
        string_ids={"task_screenshot_artifact_ids": "ab"},
    )
    before = copy.deepcopy(tree)

    screenshot_ids, download_ids = WorkflowService._collect_artifact_ids(tree)

    assert screenshot_ids == ["s_shared", "s_shared", "ws_1", "a", "b"]
    assert download_ids == ["d_shared", "d_shared"]
    assert tree == before
    assert WorkflowService._collect_artifact_ids("scalar root") == ([], [])


def test_collect_artifact_ids_never_recurses_into_scalar_children():
    from skyvern.forge.sdk.workflow.service import WorkflowService

    real = WorkflowService._collect_artifact_ids
    entered: list[object] = []

    def observe(value):
        entered.append(value)
        return real(value)

    tree = {
        "rows": [{"id": 1, "name": "a", "tags": ["x", "y"]}, 3, "z", None],
        "block": {"task_screenshot_artifact_ids": ["s_1"], "downloaded_file_artifact_ids": ["d_1"]},
        "note": "n",
    }
    with patch.object(WorkflowService, "_collect_artifact_ids", staticmethod(observe)):
        screenshot_ids, download_ids = WorkflowService._collect_artifact_ids(tree)

    assert (screenshot_ids, download_ids) == (["s_1"], ["d_1"])
    assert entered[0] is tree
    assert all(isinstance(child, (dict, list)) for child in entered)


@pytest.mark.asyncio
async def test_refresh_with_only_the_database_stubbed_rebuilds_urls_in_place_and_keeps_legacy_fallback():
    """Real refresh, scoping, URL and FileInfo construction; only database reads are stubbed. A legacy
    block without artifact ids still refreshes by filename, and scalar data is left as-is."""
    from skyvern.config import settings
    from skyvern.forge.sdk.workflow.service import WorkflowService

    def bundled(artifact_id: str, artifact_type: ArtifactType, name: str) -> Artifact:
        return Artifact(
            artifact_id=artifact_id,
            artifact_type=artifact_type,
            uri=f"s3://bucket/o_real/wr_1/{name}",
            bundle_key=name,
            organization_id="o_real",
            run_id="wr_1",
            checksum=f"sha-{artifact_id}",
            created_at="2026-04-25T00:00:00Z",
            modified_at="2026-04-25T00:00:00Z",
        )

    shot_current = bundled("s_current", ArtifactType.SCREENSHOT_FINAL, "current.png")
    shot_other_attempt = bundled("s_other", ArtifactType.SCREENSHOT_FINAL, "other.png")
    download = bundled("d_1", ArtifactType.DOWNLOAD, "invoice.pdf")
    legacy_download = bundled("d_legacy", ArtifactType.DOWNLOAD, "legacy.zip")
    rows = {a.artifact_id: a for a in (shot_current, shot_other_attempt, download)}

    block = {
        "task_screenshot_artifact_ids": ["s_other", "s_current"],
        "workflow_screenshot_artifact_ids": [],
        "downloaded_file_artifact_ids": ["d_1"],
    }
    legacy_block = {
        "task_screenshot_artifact_ids": [],
        "workflow_screenshot_artifact_ids": [],
        "downloaded_file_artifact_ids": None,
        "downloaded_files": [{"url": "https://stale.example/legacy.zip", "filename": "legacy.zip"}],
    }
    extracted = [{"row": i, "values": [i, str(i), None, True]} for i in range(3)]
    tree = {"out": [block, legacy_block], "extracted_information": extracted, "count": 3}

    get_by_ids = AsyncMock(side_effect=lambda ids, _org: [rows[i] for i in ids if i in rows])
    manager = ArtifactManager()
    with (
        patch("skyvern.forge.sdk.workflow.service.app.DATABASE.artifacts.get_artifacts_by_ids", new=get_by_ids),
        patch(
            "skyvern.forge.sdk.workflow.service.app.DATABASE.artifacts.list_artifacts_for_run_by_type",
            new=AsyncMock(return_value=[legacy_download]),
        ),
        patch(
            "skyvern.forge.sdk.workflow.service.app.DATABASE.organizations.get_organization",
            new=AsyncMock(return_value=None),
        ),
        patch(
            "skyvern.forge.sdk.workflow.service.app.ARTIFACT_MANAGER.resolve_artifact_url_expiry_seconds",
            new=manager.resolve_artifact_url_expiry_seconds,
        ),
        patch(
            "skyvern.forge.sdk.workflow.service.app.ARTIFACT_MANAGER.resolve_share_url", new=manager.resolve_share_url
        ),
    ):
        result = await WorkflowService()._refresh_output_urls(
            tree,
            organization_id="o_real",
            workflow_run_id="wr_1",
            current_attempt_artifacts=[shot_current, download],
        )

    base = settings.SKYVERN_BASE_URL.rstrip("/")
    assert result is tree and result["out"][0] is block and result["out"][1] is legacy_block
    assert get_by_ids.await_args.args[0] == ["s_current", "d_1"]
    assert [url.split("?")[0] for url in block["task_screenshots"]] == [f"{base}/v1/artifacts/s_current/content"]
    assert block["downloaded_file_urls"][0].startswith(f"{base}/v1/artifacts/d_1/content")
    assert [(f["filename"], f["checksum"], f["artifact_id"]) for f in block["downloaded_files"]] == [
        ("invoice.pdf", "sha-d_1", "d_1")
    ]
    assert legacy_block["downloaded_file_urls"][0].startswith(f"{base}/v1/artifacts/d_legacy/content")
    assert [f["filename"] for f in legacy_block["downloaded_files"]] == ["legacy.zip"]
    assert result["extracted_information"] is extracted
    assert extracted == [{"row": i, "values": [i, str(i), None, True]} for i in range(3)]


@pytest.mark.asyncio
@pytest.mark.parametrize("foreign_readable", [True, False])
@pytest.mark.parametrize("enforced", [True, False])
async def test_refresh_signs_only_references_the_run_can_read(enforced: bool, foreign_readable: bool):
    """A block output can name any artifact or task id of its organization. With the read check enforced, only the
    run's own references of the expected kind and ones the run itself can read are shown; otherwise all resolve."""

    def artifact(artifact_id: str, artifact_type: ArtifactType, workflow_run_id: str | None) -> Artifact:
        return Artifact(
            artifact_id=artifact_id,
            artifact_type=artifact_type,
            uri=f"s3://bucket/{artifact_id}",
            organization_id="o_1",
            workflow_run_id=workflow_run_id,
            created_at="2026-11-23T00:00:00Z",
            modified_at="2026-11-23T00:00:00Z",
        )

    rows = {
        a.artifact_id: a
        for a in (
            artifact("s_own", ArtifactType.SCREENSHOT_FINAL, "wr_1"),
            artifact("s_other_run", ArtifactType.SCREENSHOT_FINAL, "wr_other"),
            artifact("s_wrong_kind", ArtifactType.LLM_PROMPT, "wr_1"),
            # A run this run started through a block is part of it, whoever may read the child.
            artifact("s_block_child", ArtifactType.SCREENSHOT_FINAL, "wr_block_child"),
            artifact("d_other_run", ArtifactType.DOWNLOAD, "wr_other"),
        )
    }
    stored_download = {"url": "https://stale.example/d_other_run.pdf", "filename": "d_other_run.pdf"}
    block = {
        "task_screenshot_artifact_ids": ["s_own", "s_other_run", "s_wrong_kind", "s_block_child"],
        "workflow_screenshot_artifact_ids": [],
        "downloaded_file_artifact_ids": ["d_other_run"],
        "downloaded_files": [{**stored_download, "artifact_id": "d_other_run"}],
        "downloaded_file_urls": [stored_download["url"]],
    }
    legacy_block = {"task_id": "tsk_other_run", "task_screenshots": ["https://stale.example/shot.png"]}
    # Older screenshot rows carry no run id; the run's own task still makes them the run's.
    own_legacy_block = {"task_id": "tsk_own", "task_screenshots": ["https://stale.example/own.png"]}
    child_legacy_block = {"task_id": "tsk_child", "task_screenshots": ["https://stale.example/child.png"]}
    # A task whose lookup fails is treated as outside the run.
    unknown_legacy_block = {"task_id": "tsk_unknown", "task_screenshots": ["https://stale.example/unknown.png"]}
    tree = {
        "block": block,
        "legacy": legacy_block,
        "own_legacy": own_legacy_block,
        "child_legacy": child_legacy_block,
        "unknown_legacy": unknown_legacy_block,
    }
    legacy_screenshots = {
        "tsk_other_run": artifact("s_legacy", ArtifactType.SCREENSHOT_FINAL, "wr_other"),
        "tsk_own": artifact("s_own_legacy", ArtifactType.SCREENSHOT_FINAL, None),
        "tsk_child": artifact("s_child_legacy", ArtifactType.SCREENSHOT_FINAL, "wr_child"),
        "tsk_unknown": artifact("s_unknown_legacy", ArtifactType.SCREENSHOT_FINAL, None),
    }
    # The run's own tasks come from the status read's task list, so they need no task lookup.
    tasks = {
        task_id: MagicMock(task_id=task_id, workflow_run_id=run)
        for task_id, run in (("tsk_other_run", "wr_other"), ("tsk_child", "wr_child"))
    }
    runs = {"wr_child": MagicMock(parent_workflow_run_id="wr_1"), "wr_other": MagicMock(parent_workflow_run_id=None)}

    def signed(artifact_id: str) -> str:
        return f"https://api.skyvern.com/v1/artifacts/{artifact_id}/content"

    def readable(
        _organization_id: str, _workflow_run_id: str, artifacts: list[Artifact], *, task_id: str | None = None
    ) -> set[str]:
        return {a.artifact_id for a in artifacts} if foreign_readable else set()

    with (
        patch(
            "skyvern.forge.sdk.workflow.service.app.DATABASE.artifacts.get_artifacts_by_ids",
            new=AsyncMock(side_effect=lambda ids, _org: [rows[i] for i in ids if i in rows]),
        ),
        patch(
            "skyvern.forge.sdk.workflow.service.app.ARTIFACT_MANAGER.resolve_artifact_url_expiry_seconds",
            new=AsyncMock(return_value=3600),
        ),
        patch(
            "skyvern.forge.sdk.workflow.service.app.ARTIFACT_MANAGER.resolve_share_url",
            new=AsyncMock(side_effect=lambda a, **_: signed(a.artifact_id)),
        ),
        patch(
            "skyvern.forge.sdk.workflow.service.app.ARTIFACT_MANAGER.get_share_links_with_bundle_support",
            new=AsyncMock(side_effect=lambda artifacts: [signed(a.artifact_id) for a in artifacts]),
        ),
        patch.object(
            WorkflowService,
            "get_recent_task_screenshot_artifacts",
            new=AsyncMock(side_effect=lambda **kwargs: [legacy_screenshots[kwargs["task_id"]]]),
        ),
        patch(
            "skyvern.forge.sdk.workflow.service.app.DATABASE.tasks.get_task",
            new=AsyncMock(side_effect=lambda task_id, **_: tasks[task_id]),
        ),
        patch(
            "skyvern.forge.sdk.workflow.service.app.DATABASE.workflow_runs.get_workflow_run",
            new=AsyncMock(side_effect=lambda workflow_run_id, **_: runs.get(workflow_run_id)),
        ),
        patch(
            "skyvern.forge.sdk.workflow.service.app.DATABASE.observer.get_child_workflow_run_ids",
            new=AsyncMock(return_value={"wr_block_child"}),
        ),
        patch(
            "skyvern.forge.sdk.workflow.service.app.AGENT_FUNCTION.readable_run_artifact_ids",
            new=AsyncMock(side_effect=readable),
        ),
        patch.object(settings, "ARTIFACT_REFERENCE_READ_CHECK", enforced),
    ):
        await WorkflowService()._refresh_output_urls(
            tree, organization_id="o_1", workflow_run_id="wr_1", run_task_ids=frozenset({"tsk_own"})
        )

    assert own_legacy_block["task_screenshots"] == [signed("s_own_legacy")]
    assert child_legacy_block["task_screenshots"] == [signed("s_child_legacy")]
    # A legacy task outside the run and its children is never the run's to show.
    assert legacy_block["task_screenshots"] == ([] if enforced else [signed("s_legacy")])
    assert unknown_legacy_block["task_screenshots"] == ([] if enforced else [signed("s_unknown_legacy")])
    if enforced and not foreign_readable:
        assert block["task_screenshots"] == [signed("s_own"), signed("s_block_child")]
        assert "d_other_run" not in str(tree)
        return
    shown = ["s_own", "s_other_run"] if enforced else ["s_own", "s_other_run", "s_wrong_kind"]
    shown.append("s_block_child")
    assert block["task_screenshots"] == [signed(artifact_id) for artifact_id in shown]
    assert block["downloaded_file_urls"] == [signed("d_other_run")]


@pytest.mark.asyncio
async def test_refresh_substitutes_screenshot_urls_from_map():
    """Screenshot artifact IDs are replaced with freshly signed URLs built from
    the pre-fetched artifact batch, not via per-block DB calls."""
    from skyvern.forge.sdk.workflow.service import WorkflowService

    block_output = {
        "task_screenshot_artifact_ids": ["s_1", "s_2"],
        "workflow_screenshot_artifact_ids": ["ws_1"],
        "downloaded_file_artifact_ids": [],
    }

    artifacts = [
        _make_artifact("s_1", "s3://bucket/s1.png", artifact_type=ArtifactType.SCREENSHOT_FINAL),
        _make_artifact("s_2", "s3://bucket/s2.png", artifact_type=ArtifactType.SCREENSHOT_FINAL),
        _make_artifact("ws_1", "s3://bucket/ws1.png", artifact_type=ArtifactType.SCREENSHOT_FINAL),
    ]

    with (
        patch(
            "skyvern.forge.sdk.workflow.service.app.DATABASE.artifacts.get_artifacts_by_ids",
            new=AsyncMock(return_value=artifacts),
        ),
        patch(
            "skyvern.forge.sdk.workflow.service.app.ARTIFACT_MANAGER.resolve_artifact_url_expiry_seconds",
            new=AsyncMock(return_value=3600),
        ),
        patch(
            "skyvern.forge.sdk.workflow.service.app.ARTIFACT_MANAGER.resolve_share_url",
            new=AsyncMock(
                side_effect=lambda artifact, **_: f"https://api.skyvern.com/v1/artifacts/{artifact.artifact_id}/content"
            ),
        ),
    ):
        service = WorkflowService()
        result = await service._refresh_output_urls(block_output, organization_id="o_1", workflow_run_id="wr_1")

    assert result["task_screenshots"] == [
        "https://api.skyvern.com/v1/artifacts/s_1/content",
        "https://api.skyvern.com/v1/artifacts/s_2/content",
    ]
    assert result["workflow_screenshots"] == [
        "https://api.skyvern.com/v1/artifacts/ws_1/content",
    ]


@pytest.mark.asyncio
async def test_refresh_scopes_screenshots_to_the_current_attempt():
    """A retried run's block outputs carry screenshot ids from every attempt; only the current
    attempt's artifacts are resolved when no historical scope is active."""
    from skyvern.forge.sdk.workflow.service import WorkflowService

    block_output = {
        "task_screenshot_artifact_ids": ["s_1", "s_2"],
        "workflow_screenshot_artifact_ids": ["ws_1"],
        "downloaded_file_artifact_ids": [],
    }
    artifacts = {
        "s_1": _make_artifact("s_1", "s3://bucket/s1.png", artifact_type=ArtifactType.SCREENSHOT_FINAL),
        "s_2": _make_artifact("s_2", "s3://bucket/s2.png", artifact_type=ArtifactType.SCREENSHOT_FINAL),
        "ws_1": _make_artifact("ws_1", "s3://bucket/ws1.png", artifact_type=ArtifactType.SCREENSHOT_FINAL),
    }
    get_artifacts_by_ids = AsyncMock(side_effect=lambda ids, _org: [artifacts[aid] for aid in ids])

    with (
        patch(
            "skyvern.forge.sdk.workflow.service.app.DATABASE.artifacts.get_artifacts_by_ids", new=get_artifacts_by_ids
        ),
        patch(
            "skyvern.forge.sdk.workflow.service.app.ARTIFACT_MANAGER.resolve_artifact_url_expiry_seconds",
            new=AsyncMock(return_value=3600),
        ),
        patch(
            "skyvern.forge.sdk.workflow.service.app.ARTIFACT_MANAGER.resolve_share_url",
            new=AsyncMock(
                side_effect=lambda artifact, **_: f"https://api.skyvern.com/v1/artifacts/{artifact.artifact_id}/content"
            ),
        ),
    ):
        result = await WorkflowService()._refresh_output_urls(
            block_output,
            organization_id="o_1",
            workflow_run_id="wr_1",
            current_attempt_artifacts=[artifacts["s_2"]],
        )

    assert result["task_screenshots"] == ["https://api.skyvern.com/v1/artifacts/s_2/content"]
    assert result["workflow_screenshots"] == []
    get_artifacts_by_ids.assert_awaited_once_with(["s_2"], "o_1")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("surface", "roundtrip"),
    [
        ("status", False),
        ("timeline", False),
        ("debug", False),
        ("renewal", False),
        ("denied-rowless-renewal", False),
        ("anonymous-rowless-renewal", False),
        ("system-status", False),
        ("denied-rowless-status", False),
        ("mixed-status", False),
        ("historical-live-status", False),
        ("historical-live-status", True),
        ("historical-deleted-status", False),
        ("historical-deleted-status", True),
        ("historical-replaced-status", False),
        ("historical-replaced-status", True),
        ("historical-unknown-status", True),
        ("denied-status", False),
        ("first-party-status", False),
        ("task-v2-status", False),
        ("task-v2-renewal", False),
    ],
)
async def test_url_only_downloads_refresh_only_from_exact_scoped_objects(
    monkeypatch: pytest.MonkeyPatch, sqlite_engine: AsyncEngine, surface: str, roundtrip: bool
) -> None:
    signing = '{"current_kid":"fixture","keys":{"fixture":{"secret":"fictional-testing-key"}}}'
    bucket = "fixture-uploads"
    base = "https://api.test"
    monkeypatch.setattr(settings, "SKYVERN_STORAGE_TYPE", "s3cloud")
    monkeypatch.setattr(settings, "ARTIFACT_CONTENT_HMAC_KEYRING", signing)
    monkeypatch.setattr(settings, "AWS_S3_BUCKET_UPLOADS", bucket)
    monkeypatch.setattr(settings, "SKYVERN_BASE_URL", base)
    storage = S3Storage()
    monkeypatch.setattr(app, "STORAGE", storage)
    monkeypatch.setattr(app, "ARTIFACT_MANAGER", ArtifactManager())
    database = AgentDB(str(sqlite_engine.url), db_engine=sqlite_engine)
    monkeypatch.setattr(app, "DATABASE", database)

    prefix = f"downloads/{settings.ENV}/o_1"
    exact = f"{prefix}/wr_1/first/report #1?.pdf"
    same_name = f"{prefix}/wr_1/second/report #1?.pdf"
    unregistered = f"{prefix}/wr_1/unregistered/report #1?.pdf"
    token_key = f"{prefix}/wr_1/token/report #1?.pdf"
    task_key = f"{prefix}/tsk_v2_1/report #1?.pdf"
    unrelated_task_key = f"{prefix}/tsk_v2_2/report #1?.pdf"
    other_task_attempt = f"{prefix}/tsk_v2_1/attempts/2/report #1?.pdf"
    foreign_run = f"{prefix}/wr_other/report #1?.pdf"
    foreign_org = f"downloads/{settings.ENV}/o_other/wr_1/report #1?.pdf"
    ambiguous = f"{prefix}/wr_1/duplicate/report #1?.pdf"
    denied = f"{prefix}/wr_1/denied/report #1?.pdf"
    missing = f"{prefix}/wr_1/missing/report #1?.pdf"
    unknown = f"{prefix}/wr_1/unknown/report #1?.pdf"
    deleted = f"{prefix}/wr_1/deleted/report #1?.pdf"
    wrong_attempt = f"{prefix}/wr_1/attempts/2/report #1?.pdf"
    original_registration = {
        "historical-deleted-status": None,
        "historical-replaced-status": "a_8",
        "historical-unknown-status": None,
    }.get(surface, "a_1")
    async with database.Session() as session:
        session.add_all(
            ArtifactModel(
                artifact_id=aid,
                artifact_type=ArtifactType.DOWNLOAD,
                uri=f"s3://{bucket}/{key}",
                organization_id=org,
                run_id=run,
            )
            for aid, key, org, run in (
                ("a_2", same_name, "o_1", "wr_1"),
                (original_registration, exact, "o_1", "wr_1"),
                ("a_3", foreign_run, "o_1", "wr_other"),
                ("a_4", foreign_org, "o_other", "wr_1"),
                ("a_5", ambiguous, "o_1", "wr_1"),
                ("a_6", ambiguous, "o_1", "wr_1"),
                ("a_7", denied, "o_1", "wr_1"),
                ("a_replacement", deleted, "o_1", "wr_1"),
            )
            if aid is not None
        )
        if surface.startswith("task-v2"):
            session.add_all(
                TaskV2Model(observer_cruise_id=aid, organization_id="o_1", workflow_run_id=run)
                for aid, run in (("tsk_v2_1", "wr_1"), ("tsk_v2_2", "wr_other"))
            )
        await session.commit()

    async def get_object_info(uri: str) -> dict:
        if uri == f"s3://{bucket}/{missing}":
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "HeadObject")
        if uri == f"s3://{bucket}/{unknown}":
            raise TimeoutError("synthetic HEAD failure")
        return {"LastModified": datetime.now(UTC)}

    async def authorize(artifact: Artifact, *_: object) -> None:
        if artifact.artifact_id == "a_7":
            raise HTTPException(status_code=403)

    monkeypatch.setattr(storage.async_client, "get_object_info", get_object_info)
    monkeypatch.setattr(
        database.workflow_runs, "get_workflow_run", AsyncMock(return_value=SimpleNamespace(browser_session_id=None))
    )
    renewal_cases = {"renewal", "denied-rowless-renewal", "anonymous-rowless-renewal"}
    principal = None
    if surface in renewal_cases | {"system-status", "denied-rowless-status"}:
        actors = {
            "renewal": "user_allowed",
            "denied-rowless-renewal": "user_session_denied",
            "denied-rowless-status": "user_folder_denied",
        }
        if actor := actors.get(surface):
            principal = RequestPrincipal("o_1", AuthKind.bearer, actor)

        async def can_read_artifacts(reader: RequestPrincipal | None, *_: object) -> bool:
            return reader is not None and reader.user_id != "user_session_denied"

        async def enforce_folder_access(reader: RequestPrincipal | None, *_: object) -> None:
            if reader is not None and reader.user_id == "user_folder_denied":
                raise HTTPException(status_code=403)

        monkeypatch.setattr(app.AGENT_FUNCTION, "should_check_browser_session_artifacts", AsyncMock(return_value=True))
        monkeypatch.setattr(app.AGENT_FUNCTION, "can_access_sessionless_artifacts", can_read_artifacts)
        monkeypatch.setattr(app.AGENT_FUNCTION, "can_access_browser_session_artifacts", can_read_artifacts)
        monkeypatch.setattr(app.AGENT_FUNCTION, "accessible_workflow_folder_ids", AsyncMock(return_value=set()))
        monkeypatch.setattr(app.AGENT_FUNCTION, "enforce_folder_access", enforce_folder_access)
    else:
        monkeypatch.setattr("skyvern.forge.sdk.workflow.service.authorize_artifact_read", authorize)

    def legacy(key: str, signature: str = "fixture") -> str:
        return f"https://{bucket}.s3.amazonaws.com/{quote(key)}?X-Amz-Signature={signature}"

    keyring = parse_keyring(signing)
    token = sign_s3_artifact_fallback_url(
        base,
        fallback=S3ArtifactFallback(bucket, token_key, "o_1", "report #1?.pdf", ArtifactType.DOWNLOAD),
        keyring=keyring,
        expiry_seconds=-60,
    )
    saved = legacy(exact)
    untouched = [legacy(key) for key in (foreign_run, foreign_org, ambiguous, unknown)]
    untouched += [f"{saved}&versionId=older"]
    untouched += [legacy(f"{prefix}/wr_other/item-{index}.pdf") for index in range(129)]
    denied_url, missing_url, deleted_url = (legacy(key) for key in (denied, missing, deleted))
    listed = [
        saved,
        token,
        denied_url,
        missing_url,
        deleted_url,
        legacy(wrong_attempt),
        *untouched,
        legacy(unregistered),
    ]
    output = {
        "files": [{"url": url} for url in (saved, token, denied_url, missing_url, deleted_url, legacy(unregistered))],
        "downloaded_file_urls": listed,
        "task_screenshot_artifact_ids": [],
        "downloaded_files": [
            {"url": saved, "filename": "report #1?.pdf"},
            {"url": deleted_url, "filename": "report #1?.pdf", "artifact_id": "a_deleted"},
        ],
        "duplicate": {"url": denied_url},
    }
    service = WorkflowService()
    now = datetime.now(UTC)
    registered_url = f"{denied_url}&X-Amz-Expires=600"
    registered_output = {
        "task_screenshot_artifact_ids": [],
        "downloaded_file_artifact_ids": ["a_7"],
        "downloaded_files": [
            {
                "url": registered_url,
                "artifact_id": "a_7",
                "filename": "report #1?.pdf",
                "checksum": "a" * 64,
                "file_size": 12,
            }
        ],
        "downloaded_file_urls": [registered_url],
        "duplicate": registered_url,
    }
    block = WorkflowRunBlock(
        workflow_run_block_id="wrb_1",
        workflow_run_id="wr_1",
        organization_id="o_1",
        block_type=BlockType.INTEGRATION_ACTION,
        created_at=now,
        modified_at=now,
        output=output,
    )
    if surface.endswith("-status"):
        workflow = Workflow(
            workflow_id="w_1",
            workflow_permanent_id="wpid_1",
            organization_id="o_1",
            title="Fixture",
            version=1,
            is_saved_task=False,
            workflow_definition=WorkflowDefinition(parameters=[], blocks=[]),
            created_at=now,
            modified_at=now,
        )
        run = WorkflowRun(
            workflow_run_id="wr_1",
            workflow_id="w_1",
            workflow_permanent_id="wpid_1",
            organization_id="o_1",
            status=WorkflowRunStatus.completed,
            created_at=now,
            modified_at=now,
        )
        stale_api = sign_artifact_url(base, "a_1", keyring=keyring, expiry_seconds=-60)
        denied_alias = sign_artifact_url(base, "a_7", keyring=keyring, expiry_seconds=900)
        unregistered_file = FileInfo(url=legacy(unregistered), filename="rowless.pdf")
        unknown_file = FileInfo(url=legacy(unknown), filename="unknown.pdf")
        registered_file = FileInfo(url=saved, filename="registered.pdf", artifact_id="a_1")
        out_of_scope = [sign_artifact_url(base, aid, keyring=keyring, expiry_seconds=-60) for aid in ("a_3", "a_4")]
        status_files = {
            "mixed-status": [registered_file, unregistered_file],
            "system-status": [registered_file, unregistered_file],
            "denied-rowless-status": [unregistered_file],
            "historical-live-status": [registered_file],
            "historical-deleted-status": [registered_file],
            "historical-replaced-status": [registered_file],
            "historical-unknown-status": [registered_file],
            "denied-status": [
                FileInfo(url=denied_url, filename="denied.pdf", artifact_id="a_7"),
                registered_file,
                unknown_file,
            ],
            "first-party-status": [FileInfo(url=url, filename="report #1?.pdf") for url in (stale_api, *out_of_scope)],
            "task-v2-status": [
                FileInfo(url=legacy(task_key), filename="task.pdf"),
                FileInfo(url=legacy(unrelated_task_key), filename="other.pdf"),
            ],
        }[surface]
        snapshot = TaskOutput.from_task(
            MagicMock(
                task_id="tsk_1",
                status=TaskStatus.completed,
                extracted_information=None,
                failure_reason=None,
                errors=[],
                failure_category=None,
            ),
            downloaded_files=status_files,
            task_screenshot_artifact_ids=[],
        ).model_dump(mode="json")
        if surface.startswith("historical-"):
            # Older TaskOutput snapshots carried the ID only in the aligned ID list.
            stored_file = snapshot["downloaded_files"][0]
            stored_file.pop("artifact_id")
            if roundtrip:
                snapshot["downloaded_files"][0] = FileInfo.model_validate(stored_file).model_dump(mode="json")
                assert snapshot["downloaded_files"][0]["artifact_id"] is None
            snapshot["original_download"] = saved if surface == "historical-live-status" else legacy(exact, "alias")
        if surface == "historical-unknown-status":
            monkeypatch.setattr(
                database.artifacts,
                "get_workflow_status_artifact_locators",
                AsyncMock(side_effect=TimeoutError("synthetic registry timeout")),
            )
        if surface == "denied-status":
            snapshot["separately_signed"] = denied_alias
        saved_output = WorkflowRunOutputParameter(
            workflow_run_id="wr_1", output_parameter_id="op_1", value=snapshot, created_at=now
        )
        monkeypatch.setattr(database.workflows, "get_workflow_for_workflow_run", AsyncMock(return_value=workflow))
        monkeypatch.setattr(database.workflow_runs, "get_workflow_run", AsyncMock(return_value=run))
        monkeypatch.setattr(service, "get_recent_workflow_screenshot_urls", AsyncMock(return_value=[]))
        monkeypatch.setattr(service, "_fetch_recording_urls", AsyncMock(return_value=([], False)))
        monkeypatch.setattr(
            service,
            "get_output_parameter_workflow_run_output_parameter_tuples",
            AsyncMock(return_value=[(SimpleNamespace(key="task"), saved_output)]),
        )
        top_files = [registered_file]
        if surface in {"system-status", "denied-rowless-status"}:
            rowless_link = sign_s3_artifact_fallback_url(
                base,
                fallback=S3ArtifactFallback(bucket, unregistered, "o_1", "rowless.pdf", ArtifactType.DOWNLOAD),
                keyring=keyring,
                expiry_seconds=900,
            )
            top_files = [FileInfo(url=rowless_link, filename="rowless.pdf")]
            if surface == "system-status":
                top_files.insert(
                    0, registered_file.model_copy(update={"url": sign_artifact_url(base, "a_1", keyring=keyring)})
                )
        if surface.startswith("historical-") and original_registration != "a_1":
            top_alias = sign_s3_artifact_fallback_url(
                base,
                fallback=S3ArtifactFallback(bucket, exact, "o_1", "registered.pdf", ArtifactType.DOWNLOAD),
                keyring=keyring,
                expiry_seconds=900,
            )
            top_files = [FileInfo(url=top_alias, filename="registered.pdf"), unknown_file]
        if surface == "denied-status":
            denied_fallback = sign_s3_artifact_fallback_url(
                base,
                fallback=S3ArtifactFallback(bucket, denied, "o_1", "denied.pdf", ArtifactType.DOWNLOAD),
                keyring=keyring,
                expiry_seconds=900,
            )
            top_files += [
                FileInfo(url=denied_alias, filename="registered alias", artifact_id="a_7"),
                FileInfo(url=denied_fallback, filename="rowless alias"),
                unknown_file,
            ]
        monkeypatch.setattr(
            storage,
            "get_downloaded_files",
            AsyncMock(side_effect=lambda *, run_id, **_: top_files if run_id == "wr_1" else []),
        )
        if surface == "denied-rowless-status":
            monkeypatch.setattr("skyvern.forge.sdk.workflow.service.get_request_principal", lambda: principal)
        if surface == "system-status":
            read_scope = browser_session_artifact_system_read()
        elif surface == "denied-rowless-status":
            read_scope = browser_session_artifact_read(principal)
        else:
            read_scope = nullcontext()
        with read_scope:
            response = await service.build_workflow_run_status_response("wpid_1", "wr_1", "o_1")
        assert response.outputs is not None
        nested = response.outputs["task"]
        assert nested["downloaded_file_urls"] == [entry["url"] for entry in nested["downloaded_files"] if entry["url"]]
        if surface.startswith("historical-"):
            if surface == "historical-live-status":
                assert [item["artifact_id"] for item in nested["downloaded_files"]] == ["a_1"]
                (file_info,) = nested["downloaded_files"]
                # The two links can be minted in different seconds.
                for url in (file_info["url"], nested["original_download"]):
                    parsed = parse_artifact_content_url(url, base)
                    assert parsed is not None and parsed.artifact_id == "a_1"
                    assert parsed.expiry and parsed.kid and parsed.sig
                    assert verify_artifact_signature(parsed.artifact_id, parsed.expiry, parsed.kid, parsed.sig, keyring)
            elif surface == "historical-unknown-status":
                assert nested["downloaded_file_urls"] == [saved]
                assert nested["original_download"] == legacy(exact, "alias")
                assert response.downloaded_files == top_files
                assert response.downloaded_file_urls == [file.url for file in top_files]
            else:
                assert nested["downloaded_file_urls"] == []
                assert (nested["original_download"], response.downloaded_file_urls) == (None, [unknown_file.url])
                assert response.downloaded_files == [unknown_file]
            return
        if surface == "denied-rowless-status":
            assert nested["downloaded_file_urls"] == []
            assert [file["url"] for file in nested["downloaded_files"]] == [None]
            assert response.downloaded_file_urls == []
            assert response.downloaded_files == []
            return
        if surface in {"mixed-status", "system-status"}:
            if surface == "system-status":
                assert response.downloaded_files == top_files
                assert response.downloaded_file_urls == [file.url for file in top_files]
                assert urlsplit(nested["downloaded_file_urls"][0]).path == "/v1/artifacts/a_1/content"
            assert len(nested["downloaded_files"]) == 2
            assert nested["downloaded_files"][0]["artifact_id"] == "a_1"
            renewed = nested["downloaded_file_urls"][1]
            assert unregistered_file.url != renewed
            minted = [(renewed, unregistered)]
        elif surface == "denied-status":
            assert response.downloaded_files == [registered_file, unknown_file]
            assert response.downloaded_file_urls == [registered_file.url, unknown_file.url]
            assert nested["separately_signed"] is None
            assert len(nested["downloaded_file_urls"]) == 2
            assert nested["downloaded_file_urls"][-1] == unknown_file.url
            return
        elif surface == "first-party-status":
            renewed, *unchanged = nested["downloaded_file_urls"]
            assert unchanged == out_of_scope
            parsed = parse_artifact_content_url(renewed, base)
            assert (
                parsed is not None
                and parsed.artifact_id == "a_1"
                and parsed.expiry
                and int(parsed.expiry) > now.timestamp()
            )
            assert renewed != stale_api
            return
        else:
            renewed, untouched_task = nested["downloaded_file_urls"]
            assert untouched_task == legacy(unrelated_task_key)
            minted = [(renewed, task_key)]
    elif surface == "task-v2-renewal":
        task_tokens = [
            sign_s3_artifact_fallback_url(
                base,
                fallback=S3ArtifactFallback(bucket, key, "o_1", "report #1?.pdf", ArtifactType.DOWNLOAD),
                keyring=keyring,
                expiry_seconds=-60,
            )
            for key in (task_key, unrelated_task_key, other_task_attempt)
        ]
        async with database.Session() as session:
            session.add(
                WorkflowRunBlockModel(
                    workflow_run_block_id="wrb_task",
                    workflow_run_id="wr_1",
                    organization_id="o_1",
                    block_type=BlockType.INTEGRATION_ACTION,
                    status="completed",
                    output={"downloaded_file_urls": task_tokens},
                )
            )
            await session.commit()
        monkeypatch.setattr(app, "WORKFLOW_SERVICE", service)
        route_app = shared_route_app(monkeypatch)
        route_app.dependency_overrides[agent_protocol.org_auth_service.get_current_org] = lambda: SimpleNamespace(
            organization_id="o_1"
        )
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=route_app), base_url=base) as client:
            responses = [
                await client.get(
                    urlsplit(url).path.removesuffix("/content") + "/signed-url",
                    params={"kid": "fixture", "workflow_run_block_id": "wrb_task"},
                )
                for url in task_tokens
            ]
        assert [item.status_code for item in responses] == [200, 404, 404]
        minted = [(responses[0].json()["signed_url"], task_key)]
    elif surface in renewal_cases:
        monkeypatch.setattr(app, "WORKFLOW_SERVICE", service)
        blocks = {
            "wrb_1": block,
            "wrb_unrelated": block.model_copy(update={"output": {"downloaded_file_urls": [saved]}}),
            "wrb_retry": block.model_copy(update={"attempt_number": 2}),
            "wrb_deleted": block.model_copy(
                update={"output": {"downloaded_files": [{"url": token, "artifact_id": "a_deleted"}]}}
            ),
        }
        monkeypatch.setattr(
            database.observer,
            "get_workflow_run_block",
            AsyncMock(side_effect=lambda block_id, **_: blocks[block_id]),
        )

        async def fixture_org() -> SimpleNamespace:
            if principal is not None:
                set_request_principal(principal, ("o_1", None), "verified")
            return SimpleNamespace(organization_id="o_1")

        route_app = shared_route_app(monkeypatch)
        route_app.add_middleware(RequestLoggingMiddleware)
        route_app.dependency_overrides[agent_protocol.org_auth_service.get_current_org] = fixture_org
        mint_path = urlsplit(token).path.removesuffix("/content") + "/signed-url"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=route_app), base_url=base) as client:
            if surface == "renewal":
                for block_id in ("wrb_unrelated", "wrb_retry", "wrb_deleted"):
                    refused = await client.get(mint_path, params={"kid": "fixture", "workflow_run_block_id": block_id})
                    assert refused.status_code == 404
            response = await client.get(mint_path, params={"kid": "fixture", "workflow_run_block_id": "wrb_1"})
        if surface != "renewal":
            assert response.status_code == 403
            assert "signed_url" not in response.json()
            return
        assert response.status_code == 200
        refreshed = {"downloaded_file_urls": [response.json()["signed_url"]]}
    elif surface == "status":
        response = await service._refresh_output_urls(
            {"legacy": copy.deepcopy(output), "registered": registered_output},
            "o_1",
            "wr_1",
        )
        assert response["registered"]["downloaded_file_urls"] == []
        assert response["registered"]["downloaded_files"][0]["url"] is None
        assert response["registered"]["duplicate"] is None
        refreshed = response["legacy"]
    elif surface == "debug":
        monkeypatch.setattr(
            database.workflows,
            "get_workflow_by_permanent_id",
            AsyncMock(
                return_value=SimpleNamespace(
                    workflow_definition=SimpleNamespace(blocks=[SimpleNamespace(label="download")])
                )
            ),
        )
        monkeypatch.setattr(
            database.debug,
            "get_latest_completed_block_run",
            AsyncMock(return_value=SimpleNamespace(workflow_run_id="wr_1", output_parameter_id="op_1")),
        )
        monkeypatch.setattr(
            database.workflow_runs,
            "get_workflow_run_output_parameter_by_id",
            AsyncMock(return_value=SimpleNamespace(value=output, created_at=datetime.now(UTC))),
        )
        refreshed = (await service.get_block_outputs_for_debug_session("wp_1", "u_1", "o_1"))["download"]
    else:
        registered_block = block.model_copy(
            update={"workflow_run_block_id": "wrb_registered", "output": registered_output}
        )
        monkeypatch.setattr(
            database.observer, "get_workflow_run_blocks", AsyncMock(return_value=[block, registered_block])
        )
        monkeypatch.setattr(
            service,
            "_outputs_choices",
            AsyncMock(
                return_value=[
                    FileInfo(url=f"{base}/v1/artifacts/a_7/content", filename="report #1?.pdf", artifact_id="a_7")
                ]
            ),
        )
        timeline = await service.get_workflow_run_timeline("wr_1", "o_1")
        by_block = {entry.block.workflow_run_block_id: entry.block.output for entry in timeline if entry.block}
        assert by_block["wrb_registered"]["downloaded_file_urls"] == []
        assert by_block["wrb_registered"]["downloaded_files"][0]["url"] is None
        assert by_block["wrb_registered"]["duplicate"] is None
        refreshed = by_block["wrb_1"]

    if surface.endswith("-status") or surface == "task-v2-renewal":
        pass  # These surfaces validate the assembled response above.
    elif surface == "renewal":
        minted = [(refreshed["downloaded_file_urls"][0], token_key)]
    else:
        assert isinstance(refreshed, dict)
        registered = refreshed["downloaded_file_urls"][0]
        assert urlsplit(registered).path == "/v1/artifacts/a_1/content"
        _, renewed, *remaining, without_row = refreshed["downloaded_file_urls"]
        assert refreshed["downloaded_files"][0]["url"] == registered
        assert refreshed["files"] == [
            {"url": registered},
            {"url": renewed},
            {"url": None},
            {"url": None},
            {"url": None},
            {"url": without_row},
        ]
        assert refreshed["duplicate"]["url"] is None
        assert remaining == untouched
        assert output["downloaded_file_urls"] == listed
        minted = [(renewed, token_key), (without_row, unregistered)]
    for url, key in minted:
        parsed = parse_artifact_content_url(url, base)
        assert parsed is not None and parsed.expiry and parsed.kid and parsed.sig
        assert verify_artifact_signature(parsed.artifact_id, parsed.expiry, parsed.kid, parsed.sig, keyring)
        fallback = decode_s3_artifact_fallback(
            parsed.artifact_id,
            uploads_bucket=bucket,
            artifacts_bucket=settings.AWS_S3_BUCKET_ARTIFACTS,
            environment=settings.ENV,
            kid=parsed.kid,
            keyring=keyring,
        )
        assert fallback is not None and fallback.key == key


@pytest.mark.asyncio
async def test_refresh_handles_missing_artifact_rows():
    """Artifact ids stored on the snapshot may not resolve (row deleted by
    data scrubber, etc.). Don't crash — keep the stored URLs as a last resort."""
    from skyvern.forge.sdk.workflow.service import WorkflowService

    persisted_block_output = {
        "task_id": "tsk_1",
        "task_screenshot_artifact_ids": [],
        "workflow_screenshot_artifact_ids": [],
        "downloaded_file_artifact_ids": ["a_missing"],
        "downloaded_files": [
            {
                "url": "https://skyvern-uploads.s3.amazonaws.com/.../old.pdf?sig=x",
                "checksum": "sha-1",
                "filename": "old.pdf",
                "modified_at": None,
            }
        ],
        "downloaded_file_urls": [
            "https://skyvern-uploads.s3.amazonaws.com/.../old.pdf?sig=x",
        ],
    }

    with patch(
        "skyvern.forge.sdk.workflow.service.app.DATABASE.artifacts.get_artifacts_by_ids",
        new=AsyncMock(return_value=[]),
    ):
        service = WorkflowService()
        refreshed = await service._refresh_output_urls(
            persisted_block_output, organization_id="o_1", workflow_run_id="wr_1"
        )

    # Falls back to whatever URL was already stored; doesn't blank out.
    assert refreshed["downloaded_files"][0]["url"] == "https://skyvern-uploads.s3.amazonaws.com/.../old.pdf?sig=x"


@pytest.mark.asyncio
async def test_refresh_falls_back_to_workflow_run_lookup_when_artifact_ids_missing():
    """Race / pre-#10580 fallback: snapshot has ``downloaded_files`` with stale
    presigned URLs but ``downloaded_file_artifact_ids`` is null/missing
    (because at block-completion time the artifact rows hadn't been created
    yet). Refresh must look up by workflow_run_id and match by filename so a
    multi-block run doesn't merge sibling blocks' downloads."""
    from skyvern.forge.sdk.artifact.models import Artifact, ArtifactType
    from skyvern.forge.sdk.workflow.service import WorkflowService

    persisted_block_output = {
        "task_id": "tsk_1",
        "task_screenshot_artifact_ids": [],
        "workflow_screenshot_artifact_ids": [],
        # No downloaded_file_artifact_ids at all — the bug case from staging.
        "downloaded_file_artifact_ids": None,
        "downloaded_files": [
            {
                "url": "https://skyvern-uploads.s3.amazonaws.com/.../mybook.zip?sig=stale",
                "checksum": "sha-1",
                "filename": "mybook.zip",
                "modified_at": None,
                "artifact_id": None,
            }
        ],
        "downloaded_file_urls": [
            "https://skyvern-uploads.s3.amazonaws.com/.../mybook.zip?sig=stale",
        ],
    }

    matching_artifact = Artifact(
        artifact_id="a_recovered",
        artifact_type=ArtifactType.DOWNLOAD,
        uri="s3://skyvern-uploads/downloads/staging/o_1/wr_1/mybook.zip",
        organization_id="o_1",
        run_id="wr_1",
        checksum="sha-1",
        created_at="2026-04-26T00:00:00Z",
        modified_at="2026-04-26T00:00:00Z",
    )
    sibling_artifact = Artifact(
        artifact_id="a_sibling",
        artifact_type=ArtifactType.DOWNLOAD,
        uri="s3://skyvern-uploads/downloads/staging/o_1/wr_1/other-block-file.zip",
        organization_id="o_1",
        run_id="wr_1",
        checksum="sha-2",
        created_at="2026-04-26T00:00:01Z",
        modified_at="2026-04-26T00:00:01Z",
    )
    fresh_file_info = FileInfo(
        url="https://api.skyvern.com/v1/artifacts/a_recovered/content?sig=fresh",
        checksum="sha-1",
        filename="mybook.zip",
        modified_at=matching_artifact.created_at,
        artifact_id="a_recovered",
    )

    with (
        patch(
            "skyvern.forge.sdk.workflow.service.app.DATABASE.artifacts.list_artifacts_for_run_by_type",
            new=AsyncMock(return_value=[matching_artifact, sibling_artifact]),
        ),
        # Patch the helper at the call site rather than the original symbol —
        # service.py imports the symbol once at module load.
        patch(
            "skyvern.forge.sdk.workflow.service._file_infos_from_download_artifacts",
            return_value=[fresh_file_info],
        ),
    ):
        service = WorkflowService()
        refreshed = await service._refresh_output_urls(
            persisted_block_output, organization_id="o_1", workflow_run_id="wr_1"
        )

    assert len(refreshed["downloaded_files"]) == 1
    assert refreshed["downloaded_files"][0]["url"].startswith(
        "https://api.skyvern.com/v1/artifacts/a_recovered/content"
    )
    assert refreshed["downloaded_file_urls"] == ["https://api.skyvern.com/v1/artifacts/a_recovered/content?sig=fresh"]
    # Sibling artifact must NOT leak in — match was filtered to mybook.zip only.
    assert refreshed["downloaded_files"][0]["filename"] == "mybook.zip"


@pytest.mark.asyncio
async def test_refresh_fallback_skips_when_no_filename():
    """Snapshot has downloaded_files but each entry lacks filename.
    No match key → don't lookup; leave snapshot untouched."""
    from skyvern.forge.sdk.workflow.service import WorkflowService

    persisted_block_output = {
        "task_id": "tsk_1",
        "task_screenshot_artifact_ids": [],
        "workflow_screenshot_artifact_ids": [],
        "downloaded_file_artifact_ids": None,
        "downloaded_files": [
            {
                "url": "https://example.com/x",
                "checksum": None,
                "filename": None,
                "modified_at": None,
                "artifact_id": None,
            }
        ],
        "downloaded_file_urls": ["https://example.com/x"],
    }

    mock_list = AsyncMock()  # must NOT be called

    with patch(
        "skyvern.forge.sdk.workflow.service.app.DATABASE.artifacts.list_artifacts_for_run_by_type",
        mock_list,
    ):
        service = WorkflowService()
        refreshed = await service._refresh_output_urls(
            persisted_block_output, organization_id="o_1", workflow_run_id="wr_1"
        )

    assert refreshed["downloaded_files"][0]["url"] == "https://example.com/x"
    mock_list.assert_not_awaited()


@pytest.mark.asyncio
async def test_refresh_fallback_skips_when_run_lookup_finds_no_match():
    """Filename in snapshot doesn't match any current run artifact (e.g.,
    legacy run that pre-dates artifact rows entirely). Leave snapshot untouched
    rather than blanking the URL."""
    from skyvern.forge.sdk.artifact.models import Artifact, ArtifactType
    from skyvern.forge.sdk.workflow.service import WorkflowService

    persisted_block_output = {
        "task_id": "tsk_1",
        "task_screenshot_artifact_ids": [],
        "workflow_screenshot_artifact_ids": [],
        "downloaded_file_artifact_ids": None,
        "downloaded_files": [
            {
                "url": "https://skyvern-uploads.s3.amazonaws.com/.../legacy.zip?sig=x",
                "checksum": "sha-1",
                "filename": "legacy.zip",
                "modified_at": None,
                "artifact_id": None,
            }
        ],
        "downloaded_file_urls": [
            "https://skyvern-uploads.s3.amazonaws.com/.../legacy.zip?sig=x",
        ],
    }

    different_artifact = Artifact(
        artifact_id="a_other",
        artifact_type=ArtifactType.DOWNLOAD,
        uri="s3://skyvern-uploads/downloads/staging/o_1/wr_1/different.zip",
        organization_id="o_1",
        run_id="wr_1",
        checksum="sha-9",
        created_at="2026-04-26T00:00:00Z",
        modified_at="2026-04-26T00:00:00Z",
    )

    with patch(
        "skyvern.forge.sdk.workflow.service.app.DATABASE.artifacts.list_artifacts_for_run_by_type",
        new=AsyncMock(return_value=[different_artifact]),
    ):
        service = WorkflowService()
        refreshed = await service._refresh_output_urls(
            persisted_block_output, organization_id="o_1", workflow_run_id="wr_1"
        )

    # No match → stored URL preserved.
    assert refreshed["downloaded_files"][0]["url"] == "https://skyvern-uploads.s3.amazonaws.com/.../legacy.zip?sig=x"


@pytest.mark.asyncio
@pytest.mark.parametrize("via_artifact_ids", [True, False])
async def test_refresh_decodes_local_snapshot_filenames(via_artifact_ids: bool):
    # Local storage percent-encodes a retry snapshot's name in its file URI; block outputs and the
    # legacy filename match must see the original name, not the encoded basename.
    from skyvern.forge.sdk.workflow.service import WorkflowService

    persisted_block_output = {
        "task_id": "tsk_1",
        "task_screenshot_artifact_ids": [],
        "workflow_screenshot_artifact_ids": [],
        "downloaded_file_artifact_ids": ["a_local"] if via_artifact_ids else None,
        "downloaded_files": [
            {
                "url": "file:///tmp/downloads/wr_1/report%20%231.pdf",
                "checksum": "sha-1",
                "filename": "report #1.pdf",
                "modified_at": None,
                "artifact_id": "a_local" if via_artifact_ids else None,
            }
        ],
        "downloaded_file_urls": ["file:///tmp/downloads/wr_1/report%20%231.pdf"],
    }
    snapshot = _make_artifact(
        "a_local", "file:///tmp/artifacts/downloads/local/o_1/wr_1/attempts/2/report%20%231.pdf", checksum="sha-1"
    )
    fresh_url = "https://api.skyvern.com/v1/artifacts/a_local/content?sig=fresh"

    with (
        patch(
            "skyvern.forge.sdk.workflow.service.app.DATABASE.artifacts.get_artifacts_by_ids",
            new=AsyncMock(return_value=[snapshot]),
        ),
        patch(
            "skyvern.forge.sdk.workflow.service.app.DATABASE.artifacts.list_artifacts_for_run_by_type",
            new=AsyncMock(return_value=[snapshot]),
        ),
        patch(
            "skyvern.forge.sdk.workflow.service.app.ARTIFACT_MANAGER.resolve_artifact_url_expiry_seconds",
            new=AsyncMock(return_value=3600),
        ),
        patch(
            "skyvern.forge.sdk.workflow.service.app.ARTIFACT_MANAGER.resolve_share_url",
            new=AsyncMock(return_value=fresh_url),
        ),
    ):
        refreshed = await WorkflowService()._refresh_output_urls(
            persisted_block_output, organization_id="o_1", workflow_run_id="wr_1"
        )

    assert [(file["filename"], file["url"]) for file in refreshed["downloaded_files"]] == [("report #1.pdf", fresh_url)]
    assert refreshed["downloaded_file_urls"] == [fresh_url]

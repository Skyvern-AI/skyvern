import asyncio
import json
from collections import defaultdict
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from pydantic import JsonValue
from pydantic_core import to_json
from sqlalchemy import delete, func, select, update

from skyvern.config import settings
from skyvern.constants import SCRUBBED_VALUE
from skyvern.exceptions import SkyvernHTTPException, WorkflowPinnedByRunGroup
from skyvern.forge import app
from skyvern.forge.agent_functions import EmberOrganizationUsage
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.core.skyvern_context import SkyvernContext
from skyvern.forge.sdk.db.enums import OrganizationAuthTokenType, WorkflowRunTriggerType
from skyvern.forge.sdk.db.models import (
    BrowserProfileModel,
    CredentialModel,
    OrganizationAuthTokenModel,
    OutputParameterModel,
    WorkflowModel,
    WorkflowParameterModel,
    WorkflowRunBlockModel,
    WorkflowRunGroupItemModel,
    WorkflowRunGroupModel,
    WorkflowRunGroupProgressSubscriptionModel,
    WorkflowRunModel,
    WorkflowRunOutputParameterModel,
    WorkflowRunParameterModel,
)
from skyvern.forge.sdk.ember import agent as agent_module
from skyvern.forge.sdk.ember import run_group_check_backs as check_backs
from skyvern.forge.sdk.ember.ask_user import AccountGroupReview, QuestionInteraction
from skyvern.forge.sdk.ember.browser_ablation import resolve_ember_tool_surface
from skyvern.forge.sdk.ember.canonical_ownership import workflow_content_fingerprint
from skyvern.forge.sdk.ember.config import EmberConfig
from skyvern.forge.sdk.ember.context import AgentResult, EmberContext
from skyvern.forge.sdk.ember.request_policy import RequestPolicy
from skyvern.forge.sdk.ember.secret_scrub import register_secret_scrub_value
from skyvern.forge.sdk.ember.tools import account_groups
from skyvern.forge.sdk.ember.tools import credentials as credentials_module
from skyvern.forge.sdk.ember.tools import ember_native_tools, mcp_hooks, workflow_update
from skyvern.forge.sdk.ember.tools.account_groups import (
    ACCOUNT_GROUP_MAX_ITEMS,
    AccountGroupRefusal,
    AccountGroupState,
    AccountGroupSubmission,
    RunGroupCheckBackSet,
    RunGroupResults,
    SingleRunSubmission,
    account_group_status,
    cancel_account_group,
    check_back_on_run_group,
    hold_account_group,
    resume_account_group,
    run_for_accounts,
    run_for_inputs,
    run_group_results,
    run_saved_workflow,
)
from skyvern.forge.sdk.ember.tools.workflow_update import (
    proposal_workflow_fingerprint,
    proposal_workflow_fingerprint_matches,
)
from skyvern.forge.sdk.ember.turn_outcome import CANCEL_TERMINAL_REASON, build_minimal_turn_outcome
from skyvern.forge.sdk.routes import ember as routes
from skyvern.forge.sdk.schemas.ember import (
    EmberApplyProposedWorkflowRequest,
    EmberChat,
    EmberChatRequest,
    EmberChatSender,
    EmberPendingTurn,
    ember_proposal_metadata,
)
from skyvern.forge.sdk.schemas.ember_turn_outcome import ResponseKind, TurnOutcome
from skyvern.forge.sdk.services import request_principal
from skyvern.forge.sdk.services.request_principal import (
    AuthKind,
    BearerIdentityStatus,
    RequestPrincipal,
    scoped_api_key_id_from_actor,
)
from skyvern.forge.sdk.workflow import response_value_caps
from skyvern.forge.sdk.workflow.authoring_yaml import workflow_to_authoring_yaml
from skyvern.forge.sdk.workflow.models.block import BlockTypeVar, CodeBlock, TaskBlock
from skyvern.forge.sdk.workflow.models.google_sheets_blocks import GoogleSheetsReadBlock
from skyvern.forge.sdk.workflow.models.parameter import (
    AzureVaultCredentialParameter,
    CredentialParameter,
    OnePasswordCredentialParameter,
    WorkflowParameter,
    WorkflowParameterType,
)
from skyvern.forge.sdk.workflow.models.workflow import (
    EMBER_TEST_WORKFLOW_CREATOR,
    Workflow,
    WorkflowDefinition,
    WorkflowRun,
    WorkflowRunStatus,
)
from skyvern.schemas.workflow_run_groups import (
    RunGroupLimits,
    WorkflowRunGroupCreateRequest,
    WorkflowRunGroupItemOutcome,
    WorkflowRunGroupItemRequest,
    WorkflowRunGroupItemState,
    WorkflowRunGroupStatus,
)
from skyvern.services import run_service
from skyvern.services import workflow_run_group_service as group_service
from skyvern.utils.secret_scrub import REDACTED_SECRET_PLACEHOLDER
from tests.unit.conftest import (
    RUN_GROUP_ORG,
    RUN_GROUP_WPID,
    GroupEnv,
    as_requester,
    make_block_output_parameter,
    run_group_definition,
    run_group_task_block,
)
from tests.unit.ember_test_helpers import make_ember_ctx

SECRET = "vault-password-fixture-81723"
ORG_KEY = RequestPrincipal(RUN_GROUP_ORG, AuthKind.api_key)


@dataclass
class Chat:
    env: GroupEnv
    ctx: EmberContext
    client: AsyncClient
    frames: asyncio.Queue[dict[str, Any]]


@pytest_asyncio.fixture
async def chat(run_group_env: GroupEnv, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Chat]:
    async with run_group_env.database.Session() as session:
        session.add_all(
            [
                CredentialModel(
                    credential_id="cred_3",
                    organization_id=RUN_GROUP_ORG,
                    name="Billing",
                    credential_type="password",
                    username="alex@example.com",
                    item_id="item_cred_3",
                ),
                CredentialModel(
                    credential_id="cred_revoked",
                    organization_id=RUN_GROUP_ORG,
                    name="Old",
                    credential_type="password",
                    item_id="item_cred_revoked",
                    deleted_at=datetime.now(UTC).replace(tzinfo=None),
                ),
            ]
        )
        await session.commit()
    await run_group_env.database.workflow_params.create_workflow_parameter(
        workflow_id="wf_1", workflow_parameter_type=WorkflowParameterType.STRING, key="note", default_value="none"
    )
    vault = SimpleNamespace(
        get_credential_item=AsyncMock(
            return_value=SimpleNamespace(credential=SimpleNamespace(password=SECRET), login_sites=None)
        )
    )
    monkeypatch.setattr(
        object.__getattribute__(app, "_inst"),
        "CREDENTIAL_VAULT_SERVICES",
        defaultdict(lambda: vault),
        raising=False,
    )
    monkeypatch.setattr(app, "CACHE", None)
    monkeypatch.setattr("skyvern.forge.sdk.ember.ask_user.QUESTION_POLL_SECONDS", 0.01)
    repo = run_group_env.database.workflow_params
    row = await repo.create_ember_chat(organization_id=RUN_GROUP_ORG, workflow_permanent_id=RUN_GROUP_WPID)
    await repo.start_ember_turn(
        organization_id=RUN_GROUP_ORG,
        workflow_copilot_chat_id=row.workflow_copilot_chat_id,
        pending_turn=EmberPendingTurn(turn_id="turn", started_at=datetime.now(UTC), cancel_token="stop"),
        user_message="Run it for my accounts",
    )
    api = FastAPI()
    api.dependency_overrides[routes.org_auth_service.get_current_org] = lambda: run_group_env.organization
    api.add_api_route("/reply", routes.ember_question_response, methods=["POST"])
    api.add_api_route("/history", routes.ember_chat_history, methods=["GET"])
    frames: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    ctx = EmberContext(
        organization_id=RUN_GROUP_ORG,
        workflow_id="wf_1",
        workflow_permanent_id=RUN_GROUP_WPID,
        workflow_yaml="",
        browser_session_id=None,
        stream=None,
        api_key="",
        turn_id="turn",
        workflow_copilot_chat_id=row.workflow_copilot_chat_id,
        ember_cancel_token="stop",
    )
    ctx.stream = SimpleNamespace(send=frames.put)
    await _seed_run(run_group_env)
    async with AsyncClient(transport=ASGITransport(app=api), base_url="http://fixture") as client:
        yield Chat(run_group_env, ctx, client, frames)


async def _seed_run(
    env: GroupEnv,
    *,
    workflow_id: str = "wf_1",
    credential_id: str = "cred_1",
    blocks: tuple[tuple[str, str, str | None], ...] = (("login", "completed", None),),
    status: WorkflowRunStatus = WorkflowRunStatus.completed,
    group: bool = True,
    credits: tuple[int, int] = (0, 0),
    note: str | None = None,
) -> str:
    workflow = await env.database.workflows.get_workflow(workflow_id)
    parameters = await app.WORKFLOW_SERVICE.get_workflow_parameters(workflow_id=workflow_id)
    login = next(parameter for parameter in parameters if parameter.key == "login")
    note_parameter = next(parameter for parameter in parameters if parameter.key == "note")
    workflow_run_id = f"wr_{uuid4().hex}"
    row_ids = [f"wrb_{uuid4().hex}" for _ in blocks]
    block_ids = {label: row_id for (label, _, _), row_id in zip(blocks, row_ids)}
    async with env.database.Session() as session:
        if group:
            group_id = f"wrg_{uuid4().hex}"
            assert workflow is not None
            session.add(
                WorkflowRunGroupModel(
                    workflow_run_group_id=group_id,
                    organization_id=RUN_GROUP_ORG,
                    workflow_permanent_id=RUN_GROUP_WPID,
                    workflow_id=workflow_id,
                    submission_key=f"seed:{workflow_run_id}:{account_groups.workflow_definition_hash(workflow)}",
                    input_fingerprint="seed",
                    status=WorkflowRunGroupStatus.finished.value,
                )
            )
            session.add(
                WorkflowRunGroupItemModel(
                    workflow_run_group_id=group_id,
                    position=0,
                    item_key=credential_id,
                    parameters={"login": credential_id},
                    workflow_run_id=workflow_run_id,
                    state=WorkflowRunGroupItemState.done.value,
                )
            )
        session.add(
            WorkflowRunModel(
                workflow_run_id=workflow_run_id,
                workflow_id=workflow_id,
                workflow_permanent_id=RUN_GROUP_WPID,
                organization_id=RUN_GROUP_ORG,
                status=status.value,
                credits_used=credits[0],
                cached_credits_used=credits[1],
            )
        )
        session.add(
            WorkflowRunParameterModel(
                workflow_run_id=workflow_run_id,
                workflow_parameter_id=login.workflow_parameter_id,
                value=credential_id,
            )
        )
        if note is not None:
            session.add(
                WorkflowRunParameterModel(
                    workflow_run_id=workflow_run_id,
                    workflow_parameter_id=note_parameter.workflow_parameter_id,
                    value=note,
                )
            )
        session.add_all(
            WorkflowRunBlockModel(
                workflow_run_block_id=row_id,
                parent_workflow_run_block_id=block_ids[parent] if parent else None,
                workflow_run_id=workflow_run_id,
                organization_id=RUN_GROUP_ORG,
                block_type="task",
                status=block_status,
                label=label,
            )
            for (label, block_status, parent), row_id in zip(blocks, row_ids)
        )
        await session.commit()
    return workflow_run_id


def _start(
    chat: Chat, credential_ids: list[str], **overrides: str | dict[str, str] | None
) -> asyncio.Task[AccountGroupSubmission | AccountGroupRefusal]:
    arguments: dict[str, Any] = {
        "credential_parameter_key": "login",
        "common_inputs": {},
        "action_summary": "Download the latest statement",
        **overrides,
    }
    # Submitting needs a requester allowed to run workflows; a principal the test already set wins.
    with as_requester(request_principal.get_request_principal() or ORG_KEY):
        return asyncio.create_task(
            run_for_accounts(chat.ctx, tool_call_id=uuid4().hex, credential_ids=credential_ids, **arguments)
        )


async def _card(chat: Chat) -> dict[str, Any]:
    while (frame := await asyncio.wait_for(chat.frames.get(), 5))["type"] != "question_required":
        pass
    return frame["interactions"][0]


async def _decide(chat: Chat, card: dict[str, Any], decision: dict[str, Any]) -> int:
    reply = await chat.client.post(
        "/reply",
        json={
            "workflow_copilot_chat_id": chat.ctx.workflow_copilot_chat_id,
            "interaction_id": card["interaction_id"],
            "account_group_decision": decision,
        },
    )
    return reply.status_code


async def _groups_from_this_chat(chat: Chat) -> int:
    prefix = account_groups.account_group_key_prefix(chat.ctx.workflow_copilot_chat_id)
    async with chat.env.database.Session() as session:
        query = select(func.count()).where(WorkflowRunGroupModel.submission_key.startswith(prefix))
        return int(await session.scalar(query) or 0)


async def _approved_group(chat: Chat, credential_ids: list[str]) -> str:
    task = _start(chat, credential_ids)
    card = await _card(chat)
    assert await _decide(chat, card, {"approved": True, "credential_ids": credential_ids}) == 200
    result = await asyncio.wait_for(task, 5)
    assert isinstance(result, AccountGroupSubmission) and result.workflow_run_group_id is not None
    return result.workflow_run_group_id


@pytest.mark.asyncio
async def test_http_approval_submits_exactly_the_checked_subset_without_secrets(chat: Chat) -> None:
    task = _start(chat, ["cred_1", "cred_2", "cred_3"])
    card = await _card(chat)
    review = card["account_group_review"]
    assert [row["credential_id"] for row in review["rows"]] == ["cred_1", "cred_2", "cred_3"]
    assert review["rows"][2]["label"] == "Billing (al***@example.com)"
    assert (review["version"], review["workflow_id"]) == (1, "wf_1")

    assert await _decide(chat, card, {"approved": True, "item_keys": ["cred_1", "cred_3"]}) == 409
    assert await _decide(chat, card, {"approved": True, "credential_ids": ["cred_1", "cred_3"]}) == 200
    result = await asyncio.wait_for(task, 5)

    assert isinstance(result, AccountGroupSubmission) and result.dispatched
    assert {row.outcome for row in result.rows} <= {"pending", "in_progress"}
    group_id = result.workflow_run_group_id
    assert group_id is not None
    items = await chat.env.database.workflow_run_groups.get_items(group_id)
    assert [(item.item_key, item.parameters) for item in items] == [
        ("cred_1", {"login": "cred_1"}),
        ("cred_3", {"login": "cred_3"}),
    ]
    history = await chat.client.get("/history", params={"workflow_copilot_chat_id": chat.ctx.workflow_copilot_chat_id})
    restored = history.json()["question_interactions"]
    assert [interaction["account_group_review"]["workflow_run_group_id"] for interaction in restored] == [group_id]
    # A backend rolled back to before account groups validates the stored response with extra="forbid".
    assert set(restored[0]["response"]) <= {"answers", "text", "skipped"}
    assert restored[0]["account_group_review"]["decision"] == {"approved": True, "credential_ids": ["cred_1", "cred_3"]}
    for surface in (card, result, restored, [item.parameters for item in items]):
        assert SECRET not in to_json(surface).decode()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "unknown",
        "duplicate",
        "other_org",
        "revoked",
        "over_limit",
    ],
)
async def test_refused_selection_shows_no_card_and_submits_nothing(chat: Chat, case: str) -> None:
    credential_ids = {
        "unknown": ["cred_1", "cred_missing"],
        "duplicate": ["cred_1", "cred_2", "cred_1"],
        "other_org": ["cred_1", "cred_foreign"],
        "revoked": ["cred_1", "cred_revoked"],
        "over_limit": [f"cred_{i}" for i in range(ACCOUNT_GROUP_MAX_ITEMS + 1)],
    }[case]

    result = await asyncio.wait_for(_start(chat, credential_ids), 5)

    assert isinstance(result, AccountGroupRefusal) and result.dispatched is False
    if case == "over_limit":
        assert all(f"'{credential_id}'" in result.error for credential_id in credential_ids)
    assert chat.frames.empty()
    assert await _groups_from_this_chat(chat) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["clean", "no_run", "older_version_child", "failed_branch", "other_account"])
async def test_the_card_reports_whether_the_saved_version_ran_cleanly_without_refusing(chat: Chat, case: str) -> None:
    async with chat.env.database.Session() as session:
        await session.execute(delete(WorkflowRunModel))
        await session.commit()
    if case == "clean":
        await _seed_run(
            chat.env,
            blocks=(("login", "completed", None), ("branch", "completed", None), ("unused_arm", "skipped", "branch")),
        )
    if case == "older_version_child":
        await _seed_run(chat.env)
        await _add_version(chat)
    if case == "failed_branch":
        await _seed_run(
            chat.env,
            blocks=(("login", "completed", None), ("branch", "completed", None), ("download", "failed", "branch")),
        )
    if case == "other_account":
        await _seed_run(chat.env, credential_id="cred_3")

    task = _start(chat, ["cred_1", "cred_2"])

    card = await _card(chat)
    review = card["account_group_review"]
    assert (review["clean_group_run_id"] is not None) is (case == "clean")
    assert [row["preselected"] for row in review["rows"]] == [True, True]
    assert await _decide(chat, card, {"approved": False}) == 200
    await asyncio.wait_for(task, 5)


@pytest.mark.asyncio
async def test_an_account_that_already_ran_starts_unchecked_without_naming_the_prior_group(chat: Chat) -> None:
    group_id = await _approved_group(chat, ["cred_1"])
    (item,) = await chat.env.database.workflow_run_groups.get_items(group_id)
    await group_service.advance_workflow_run_group(group_id)
    await chat.env.database.workflow_runs.update_workflow_run(item.workflow_run_id, status=WorkflowRunStatus.completed)
    await group_service.advance_workflow_run_group(group_id)

    task = _start(chat, ["cred_1", "cred_2"])

    card = await _card(chat)
    rows = card["account_group_review"]["rows"]
    assert [(row["credential_id"], row["prior_outcome"], row["preselected"]) for row in rows] == [
        ("cred_1", "completed", False),
        ("cred_2", None, True),
    ]
    assert await _decide(chat, card, {"approved": False}) == 200
    await asyncio.wait_for(task, 5)


async def _add_version(
    chat: Chat, workflow_id: str = "wf_2", version: int = 2, *, deleted: bool = False, created_by: str | None = None
) -> None:
    async with chat.env.database.Session() as session:
        session.add(
            WorkflowModel(
                workflow_id=workflow_id,
                workflow_permanent_id=RUN_GROUP_WPID,
                organization_id=RUN_GROUP_ORG,
                title="Workflow",
                version=version,
                workflow_definition=run_group_definition(run_group_task_block()),
                deleted_at=datetime.now(UTC).replace(tzinfo=None) if deleted else None,
                created_by=created_by,
            )
        )
        await session.commit()
    await chat.env.database.workflow_params.create_workflow_parameter(
        workflow_id=workflow_id,
        workflow_parameter_type=WorkflowParameterType.CREDENTIAL_ID,
        key="login",
        default_value=None,
    )


async def _edit_in_place(chat: Chat, version: int = 1) -> None:
    async with chat.env.database.Session() as session:
        await session.execute(
            update(WorkflowModel)
            .where(WorkflowModel.workflow_permanent_id == RUN_GROUP_WPID)
            .where(WorkflowModel.version == version)
            .values(modified_at=datetime.now(UTC).replace(tzinfo=None) + timedelta(seconds=5))
        )
        await session.commit()


async def _retype_param(chat: Chat) -> None:
    async with chat.env.database.Session() as session:
        await session.execute(
            update(WorkflowParameterModel)
            .where(WorkflowParameterModel.key == "login")
            .values(workflow_parameter_type="string")
        )
        await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    ["decline", "new_version", "edited_in_place", "param_retyped"],
)
async def test_decline_or_stale_approval_dispatches_nothing(chat: Chat, case: str) -> None:
    task = _start(chat, ["cred_1", "cred_2"])
    card = await _card(chat)
    if case == "decline":
        assert await _decide(chat, card, {"approved": False}) == 200
    else:
        stale: dict[str, Callable[[Chat], Awaitable[None]]] = {
            "new_version": _add_version,
            "edited_in_place": _edit_in_place,
            "param_retyped": _retype_param,
        }
        await stale[case](chat)
        assert await _decide(chat, card, {"approved": True, "credential_ids": ["cred_1", "cred_2"]}) == 200

    result = await asyncio.wait_for(task, 5)

    if case == "decline":
        assert isinstance(result, AccountGroupSubmission) and not result.dispatched
    else:
        assert isinstance(result, AccountGroupRefusal) and result.dispatched is False
    assert await _groups_from_this_chat(chat) == 0


@pytest.mark.asyncio
async def test_ember_restore_is_refused_while_the_group_runs(chat: Chat) -> None:
    await _approved_group(chat, ["cred_1", "cred_2"])

    saved = await app.WORKFLOW_SERVICE.get_workflow_by_permanent_id(
        workflow_permanent_id=RUN_GROUP_WPID, organization_id=RUN_GROUP_ORG
    )
    with pytest.raises(WorkflowPinnedByRunGroup):
        await routes._restore_workflow_definition(saved, RUN_GROUP_ORG)


async def _running_group_of_three(chat: Chat) -> str:
    group_id = await _approved_group(chat, ["cred_1", "cred_2", "cred_3"])
    await group_service.advance_workflow_run_group(group_id)
    first, second, _ = await chat.env.database.workflow_run_groups.get_items(group_id)
    await chat.env.database.workflow_runs.update_workflow_run(first.workflow_run_id, status=WorkflowRunStatus.completed)
    await group_service.advance_workflow_run_group(group_id)
    await chat.env.database.workflow_runs.update_workflow_run(second.workflow_run_id, status=WorkflowRunStatus.running)
    while not chat.frames.empty():
        chat.frames.get_nowait()
    return group_id


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["approve", "decline"])
async def test_only_an_approved_cancel_card_cancels_the_group(chat: Chat, answer: str) -> None:
    group_id = await _running_group_of_three(chat)

    task = asyncio.create_task(
        cancel_account_group(chat.ctx, tool_call_id="call-cancel", workflow_run_group_id=group_id)
    )
    card = await _card(chat)
    unfinished = card["account_group_cancel"]["unfinished_rows"]
    assert [(row["credential_id"], row["outcome"]) for row in unfinished] == [
        ("cred_2", "in_progress"),
        ("cred_3", "pending"),
    ]
    assert await _decide(chat, card, {"approved": answer == "approve", "credential_ids": []}) == 200
    result = await asyncio.wait_for(task, 5)
    assert isinstance(result, AccountGroupState) and result.cancel_approved is (answer == "approve")

    group = await group_service.get_workflow_run_group(group_id, RUN_GROUP_ORG)
    if answer == "approve":
        assert [item.outcome for item in group.items] == [
            WorkflowRunGroupItemOutcome.completed,
            WorkflowRunGroupItemOutcome.unknown,
            WorkflowRunGroupItemOutcome.canceled,
        ]
    else:
        assert group.status == WorkflowRunGroupStatus.active
        assert WorkflowRunGroupItemOutcome.canceled not in [item.outcome for item in group.items]


@pytest.mark.parametrize("withheld_by", [None, "browser_authority", "rollback_flag"])
def test_withholding_submission_hides_only_the_tools_that_start_runs(
    monkeypatch: pytest.MonkeyPatch, withheld_by: str | None
) -> None:
    if withheld_by == "rollback_flag":
        monkeypatch.setattr(settings, "EMBER_ACCOUNT_GROUP_SUBMIT_ENABLED", False)
    surface = resolve_ember_tool_surface(
        mode=None,
        native_tools=ember_native_tools(
            supports_question_tool=True,
            supports_account_group_card=True,
            supports_run_group_resume_card=True,
            browser_code_available=False,
            run_tools_available=True,
        ),
        alias_map={},
        overlays={},
        browser_tools_available=withheld_by != "browser_authority",
    )

    names = set(surface.ordered_native_names)
    assert {"get_account_group_status", "get_run_group_results", "cancel_account_group"} <= names
    assert ("run_workflow_for_accounts" in names) is (withheld_by is None)
    assert ("resume_account_group" in names) is (withheld_by != "rollback_flag")


@pytest.mark.asyncio
async def test_retry_starts_running_and_repeat_risk_rows_unchecked(chat: Chat) -> None:
    group_id = await _approved_group(chat, ["cred_1", "cred_2", "cred_3"])

    early = _start(chat, ["cred_1", "cred_2", "cred_3"])
    early_card = await _card(chat)
    assert [row["preselected"] for row in early_card["account_group_review"]["rows"]] == [False] * 3
    assert await _decide(chat, early_card, {"approved": False}) == 200
    await asyncio.wait_for(early, 5)

    items = await chat.env.database.workflow_run_groups.get_items(group_id)
    for item, status in zip(
        items, (WorkflowRunStatus.completed, WorkflowRunStatus.failed, WorkflowRunStatus.failed), strict=True
    ):
        await group_service.advance_workflow_run_group(group_id)
        if item.item_key == "cred_3":
            await chat.env.database.workflow_runs.update_workflow_run(item.workflow_run_id, script_id="s_1")
        await chat.env.database.workflow_runs.update_workflow_run(
            item.workflow_run_id, status=status, failure_reason=f"page said: wrong password for {item.item_key}"
        )
    await group_service.advance_workflow_run_group(group_id)

    status = await account_group_status(chat.ctx, group_id)
    assert isinstance(status, AccountGroupState) and "wrong password" not in status.model_dump_json()
    assert [row.outcome for row in status.rows] == [
        WorkflowRunGroupItemOutcome.completed,
        WorkflowRunGroupItemOutcome.failed,
        WorkflowRunGroupItemOutcome.unknown,
    ]

    retry = _start(chat, ["cred_1", "cred_2", "cred_3"])
    card = await _card(chat)
    rows = card["account_group_review"]["rows"]
    assert [(row["prior_outcome"], row["preselected"]) for row in rows] == [
        ("completed", False),
        ("failed", True),
        ("unknown", False),
    ]

    assert await _decide(chat, card, {"approved": True, "credential_ids": ["cred_1", "cred_2"]}) == 200
    result = await asyncio.wait_for(retry, 5)

    assert isinstance(result, AccountGroupSubmission)
    retry_id = result.workflow_run_group_id
    assert [row.credential_id for row in result.repeated_after_prior_effect] == ["cred_1"]
    retry_items = await chat.env.database.workflow_run_groups.get_items(retry_id)
    assert [item.item_key for item in retry_items] == ["cred_1", "cred_2"]
    assert not {item.workflow_run_id for item in retry_items} & {item.workflow_run_id for item in items}


@pytest.mark.asyncio
async def test_an_account_that_ran_elsewhere_after_the_review_refuses_the_approval(chat: Chat) -> None:
    task = _start(chat, ["cred_1", "cred_2"])
    card = await _card(chat)
    await group_service.submit_workflow_run_group(
        chat.env.organization,
        WorkflowRunGroupCreateRequest(
            workflow_id=RUN_GROUP_WPID,
            submission_key=f"{account_groups.account_group_key_prefix('wcc_other')}interaction:hash",
            items=[WorkflowRunGroupItemRequest(key="cred_1", parameters={"login": "cred_1"})],
        ),
    )

    assert await _decide(chat, card, {"approved": True, "credential_ids": ["cred_1", "cred_2"]}) == 200
    result = await asyncio.wait_for(task, 5)

    assert isinstance(result, AccountGroupRefusal) and result.dispatched is False
    assert await _groups_from_this_chat(chat) == 0


@pytest.mark.asyncio
async def test_a_group_started_elsewhere_after_the_recheck_is_caught_under_the_creation_lock(
    chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    recheck = account_groups._recheck_approval

    async def recheck_then_race(
        ctx: EmberContext, review: AccountGroupReview, approved_ids: list[str]
    ) -> dict[str, str]:
        latest_groups = await recheck(ctx, review, approved_ids)
        await group_service.submit_workflow_run_group(
            chat.env.organization,
            WorkflowRunGroupCreateRequest(
                workflow_id=RUN_GROUP_WPID,
                submission_key=f"{account_groups.account_group_key_prefix('wcc_other')}interaction:hash",
                items=[WorkflowRunGroupItemRequest(key="cred_1", parameters={"login": "cred_1"})],
            ),
        )
        return latest_groups

    monkeypatch.setattr(account_groups, "_recheck_approval", recheck_then_race)
    task = _start(chat, ["cred_1", "cred_2"])
    card = await _card(chat)

    assert await _decide(chat, card, {"approved": True, "credential_ids": ["cred_1", "cred_2"]}) == 200
    result = await asyncio.wait_for(task, 5)

    assert isinstance(result, AccountGroupRefusal) and result.status_code == 409
    assert await _groups_from_this_chat(chat) == 0


@pytest.mark.asyncio
async def test_an_account_replaced_under_the_same_id_after_the_review_refuses_the_approval(chat: Chat) -> None:
    task = _start(chat, ["cred_1", "cred_3"])
    card = await _card(chat)
    async with chat.env.database.Session() as session:
        await session.execute(
            update(CredentialModel).where(CredentialModel.credential_id == "cred_3").values(username="al@example.com")
        )
        await session.commit()

    assert await _decide(chat, card, {"approved": True, "credential_ids": ["cred_1", "cred_3"]}) == 200
    result = await asyncio.wait_for(task, 5)

    assert isinstance(result, AccountGroupRefusal) and "cred_3" in result.error
    assert await _groups_from_this_chat(chat) == 0


@pytest.mark.asyncio
async def test_history_does_not_link_a_group_that_claimed_the_card_key_with_other_inputs(chat: Chat) -> None:
    task = _start(chat, ["cred_1", "cred_2"])
    card = await _card(chat)
    review = card["account_group_review"]
    await group_service.submit_workflow_run_group(
        chat.env.organization,
        WorkflowRunGroupCreateRequest(
            workflow_id=RUN_GROUP_WPID,
            submission_key=account_groups.account_group_submission_key(
                chat.ctx.workflow_copilot_chat_id, card["interaction_id"], review["definition_hash"]
            ),
            items=[WorkflowRunGroupItemRequest(key="cred_1", parameters={"login": "cred_1", "note": "other"})],
        ),
    )

    assert await _decide(chat, card, {"approved": True, "credential_ids": ["cred_1", "cred_2"]}) == 200
    assert isinstance(await asyncio.wait_for(task, 5), AccountGroupRefusal)

    history = await chat.client.get("/history", params={"workflow_copilot_chat_id": chat.ctx.workflow_copilot_chat_id})
    (restored,) = history.json()["question_interactions"]
    assert restored["account_group_review"]["workflow_run_group_id"] is None


@pytest.mark.asyncio
async def test_a_proposal_published_while_the_card_waits_refuses_the_approval(chat: Chat) -> None:
    task = _start(chat, ["cred_1", "cred_2"])
    card = await _card(chat)
    chat.ctx.has_staged_proposal = True

    assert await _decide(chat, card, {"approved": True, "credential_ids": ["cred_1", "cred_2"]}) == 200
    result = await asyncio.wait_for(task, 5)

    assert isinstance(result, AccountGroupRefusal) and result.dispatched is False
    assert await _groups_from_this_chat(chat) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("saved_by", [None, EMBER_TEST_WORKFLOW_CREATOR])
async def test_only_a_saved_version_after_the_recheck_refuses_at_group_creation(
    chat: Chat, monkeypatch: pytest.MonkeyPatch, saved_by: str | None
) -> None:
    recheck = account_groups._recheck_approval

    async def recheck_then_save_a_version(
        ctx: EmberContext, review: AccountGroupReview, approved_ids: list[str]
    ) -> dict[str, str]:
        latest_groups = await recheck(ctx, review, approved_ids)
        await _add_version(chat, created_by=saved_by)
        return latest_groups

    monkeypatch.setattr(account_groups, "_recheck_approval", recheck_then_save_a_version)
    task = _start(chat, ["cred_1", "cred_2"])
    card = await _card(chat)

    assert await _decide(chat, card, {"approved": True, "credential_ids": ["cred_1", "cred_2"]}) == 200
    result = await asyncio.wait_for(task, 5)

    if saved_by is None:
        assert isinstance(result, AccountGroupRefusal) and result.status_code == 409
        assert await _groups_from_this_chat(chat) == 0
    else:
        assert isinstance(result, AccountGroupSubmission) and result.dispatched


@pytest.mark.asyncio
async def test_a_common_input_cannot_bind_an_unapproved_connected_account(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(credentials_module, "connected_account_choices", AsyncMock(return_value=None))
    workflow = SimpleNamespace(
        workflow_definition={
            "parameters": [{"key": "note", "parameter_type": "workflow", "default_value": "none"}],
            "blocks": [
                {
                    "label": "read",
                    "block_type": "google_sheets_read",
                    "spreadsheet_url": "https://example.com",
                    "credential_id": "{{ note }}",
                }
            ],
        }
    )
    ctx = make_ember_ctx(request_policy=RequestPolicy(run_approved_connection_ids=["goac_approved"]))

    with pytest.raises(account_groups.AccountGroupRefused):
        await account_groups._check_connected_accounts(ctx, workflow, {"note": "goac_unapproved"})
    await account_groups._check_connected_accounts(ctx, workflow, {"note": "goac_approved"})


async def _run_count(chat: Chat) -> int:
    async with chat.env.database.Session() as session:
        return int(await session.scalar(select(func.count()).select_from(WorkflowRunModel)) or 0)


@contextmanager
def _in_turn(principal: RequestPrincipal) -> Iterator[None]:
    # A run created inside the turn's context would inherit its copilot_session_id.
    turn = SkyvernContext(organization_id=RUN_GROUP_ORG, request_id="req_turn", copilot_session_id="wcc_turn")
    token = request_principal._request_principal.set(
        (("fixture", None, None, None), principal, BearerIdentityStatus.no_bearer)
    )
    try:
        with skyvern_context.scoped(turn):
            yield
    finally:
        request_principal._request_principal.reset(token)


def _start_single_run(
    chat: Chat, inputs: dict[str, JsonValue], principal: RequestPrincipal = ORG_KEY
) -> asyncio.Task[SingleRunSubmission | AccountGroupRefusal]:
    with _in_turn(principal):
        return asyncio.create_task(
            run_saved_workflow(
                chat.ctx, tool_call_id=uuid4().hex, inputs=inputs, action_summary="Download the latest statement"
            )
        )


async def _restored_review(chat: Chat) -> dict[str, Any]:
    history = await chat.client.get("/history", params={"workflow_copilot_chat_id": chat.ctx.workflow_copilot_chat_id})
    (restored,) = history.json()["question_interactions"]
    return restored


async def _end_turn_into_history(chat: Chat, snapshot: dict[str, Any], *, clear_pending: bool = True) -> None:
    repo = chat.env.database.workflow_params
    chat_id = chat.ctx.workflow_copilot_chat_id
    assert chat_id is not None
    await repo.create_ember_chat_message(
        organization_id=RUN_GROUP_ORG,
        workflow_copilot_chat_id=chat_id,
        sender=EmberChatSender.AI,
        content="Stopped",
        turn_outcome=TurnOutcome(response_kind=ResponseKind.RECOVER, copilot_turn_id="turn"),
        narrative_payload={
            "turnId": "turn",
            "turnIndex": 0,
            "questionInteractions": [snapshot],
            "designStarted": False,
            "designEnded": False,
            "draft": None,
            "blocks": [],
            "terminal": "stopped",
            "terminalMessage": None,
            "narrativeSummary": None,
            "priorBlockCount": None,
            "designActivity": [],
            "startedAt": None,
            "endedAt": None,
        },
    )
    if clear_pending:
        await repo.clear_pending_ember_turn(RUN_GROUP_ORG, chat_id, "turn")


async def _save_profile_default_and_fixed_credential(chat: Chat) -> None:
    now = datetime.now(UTC)
    fixed = CredentialParameter(
        key="portal",
        credential_parameter_id="cp_portal",
        workflow_id="wf_1",
        credential_id="cred_2",
        created_at=now,
        modified_at=now,
    )
    async with chat.env.database.Session() as session:
        session.add(BrowserProfileModel(browser_profile_id="bp_saved", organization_id=RUN_GROUP_ORG, name="Saved"))
        await session.execute(
            update(WorkflowModel)
            .where(WorkflowModel.workflow_id == "wf_1")
            .values(
                browser_profile_id="bp_saved",
                workflow_definition=WorkflowDefinition(parameters=[fixed], blocks=[run_group_task_block()]).model_dump(
                    mode="json"
                ),
            )
        )
        await session.execute(
            update(WorkflowParameterModel).where(WorkflowParameterModel.key == "login").values(default_value="cred_3")
        )
        await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("login_source", "requester"),
    [("inputs", "scoped_key"), ("saved_default", "member"), ("explicit_null", "scoped_key")],
)
async def test_an_approved_single_run_starts_one_real_run_of_the_reviewed_version_with_the_shown_accounts(
    chat: Chat, login_source: str, requester: str
) -> None:
    await _save_profile_default_and_fixed_credential(chat)
    before = await _run_count(chat)
    # An explicit null takes the saved default, as the run service resolves it, so the card must show that account.
    login: dict[str, JsonValue] = {"inputs": {"login": "cred_3"}, "explicit_null": {"login": None}}.get(
        login_source, {}
    )
    inputs: dict[str, JsonValue] = {"note": "May"} | login
    linked_at_dispatch: list[str | None] = []
    context_at_dispatch: list[tuple[str | None, str | None]] = []

    async def read_link(_: str) -> None:
        linked_at_dispatch.append((await _restored_review(chat))["account_group_review"].get("workflow_run_id"))
        run_context = skyvern_context.current()
        assert run_context is not None
        context_at_dispatch.append((run_context.request_id, run_context.copilot_session_id))

    chat.env.executor.before_queue = read_link
    principal = (
        RequestPrincipal(
            RUN_GROUP_ORG, AuthKind.scoped_api_key, api_key_token_id="tok_scoped", api_key_access_mode="scoped"
        )
        if requester == "scoped_key"
        else RequestPrincipal(RUN_GROUP_ORG, AuthKind.bearer, "user_member", "org:member")
    )
    task = _start_single_run(chat, inputs, principal)
    card = await _card(chat)
    review = card["account_group_review"]
    assert review["single_run"] is True
    # The definition's fixed "portal" login runs as the saved workflow binds it and stays off the shared card.
    assert [(row["parameter_key"], row["label"]) for row in review["rows"]] == [
        ("login", "Billing (al***@example.com)")
    ]
    assert review["common_inputs"] == {"note": "May"}
    assert await _run_count(chat) == before

    assert await _decide(chat, card, {"approved": True, "credential_ids": ["cred_3"]}) == 200
    result = await asyncio.wait_for(task, 5)

    assert isinstance(result, SingleRunSubmission) and result.dispatched and result.workflow_run_id is not None
    assert await _run_count(chat) == before + 1
    run = await chat.env.database.workflow_runs.get_workflow_run(result.workflow_run_id, organization_id=RUN_GROUP_ORG)
    assert run is not None
    assert (run.workflow_id, run.trigger_type, run.copilot_session_id) == ("wf_1", WorkflowRunTriggerType.manual, None)
    assert run.browser_profile_id == "bp_saved" and not run.start_fresh_browser
    if requester == "scoped_key":
        assert scoped_api_key_id_from_actor(run.requested_by) == "tok_scoped"
    else:
        assert run.created_by == "user_member"
    parameters = await chat.env.database.workflow_runs.get_workflow_run_parameters(result.workflow_run_id)
    assert {parameter.key: value.value for parameter, value in parameters} == {"login": "cred_3", "note": "May"}
    assert chat.env.executor.executed == [result.workflow_run_id]
    assert linked_at_dispatch == [result.workflow_run_id]
    assert context_at_dispatch == [("req_turn", None)]
    restored = await _restored_review(chat)
    assert restored["account_group_review"]["workflow_run_id"] == result.workflow_run_id
    assert await _groups_from_this_chat(chat) == 0
    assert SECRET not in to_json([card, result, restored]).decode()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "decline",
        "new_version",
        "edited_in_place",
        "account_changed",
        "proposal_published",
        "partial_approval",
        "default_added",
        "edited_while_waiting_for_slot",
    ],
)
async def test_a_declined_or_stale_single_run_starts_nothing(
    chat: Chat, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    before = await _run_count(chat)
    # default_added: the card showed no login, then a saved default appears without touching modified_at.
    task = _start_single_run(chat, {} if case == "default_added" else {"login": "cred_3"})
    card = await _card(chat)
    decision: dict[str, Any] = {"approved": True, "credential_ids": [] if case == "default_added" else ["cred_3"]}
    if case == "default_added":
        async with chat.env.database.Session() as session:
            await session.execute(
                update(WorkflowParameterModel)
                .where(WorkflowParameterModel.key == "login")
                .values(default_value="cred_3")
            )
            await session.commit()
    elif case == "edited_while_waiting_for_slot":
        # Another chat's auto-accept saves over the version after the recheck, while no run row holds it yet.
        @asynccontextmanager
        async def slot_after_an_in_place_save(_: str) -> AsyncIterator[None]:
            await _edit_in_place(chat)
            yield

        monkeypatch.setattr(account_groups, "run_submission_slot", slot_after_an_in_place_save)
    elif case == "decline":
        decision = {"approved": False}
    elif case == "new_version":
        await _add_version(chat)
    elif case == "edited_in_place":
        await _edit_in_place(chat)
    elif case == "account_changed":
        async with chat.env.database.Session() as session:
            await session.execute(
                update(CredentialModel)
                .where(CredentialModel.credential_id == "cred_3")
                .values(username="al@example.com")
            )
            await session.commit()
    elif case == "proposal_published":
        chat.ctx.has_staged_proposal = True
    elif case == "partial_approval":
        decision = {"approved": True, "credential_ids": []}

    status = await _decide(chat, card, decision)

    if case == "partial_approval":
        assert status == 409
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task
    else:
        assert status == 200
        result = await asyncio.wait_for(task, 5)
        assert result.dispatched is False
    assert await _run_count(chat) == before
    assert chat.env.executor.executed == []


@pytest.mark.asyncio
async def test_a_single_run_with_a_secret_input_shows_no_card(chat: Chat) -> None:
    register_secret_scrub_value(chat.ctx, SECRET)
    before = await _run_count(chat)

    result = await asyncio.wait_for(_start_single_run(chat, {"login": "cred_3", "note": SECRET}), 5)

    assert isinstance(result, AccountGroupRefusal) and result.dispatched is False
    assert "secret" in result.error and SECRET not in result.error
    assert chat.frames.empty()
    assert await _run_count(chat) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("inputs", [{}, {"login": "   "}])
async def test_a_credential_input_with_no_value_runs_without_a_credential_as_run_does(
    chat: Chat, inputs: dict[str, JsonValue]
) -> None:
    before = await _run_count(chat)
    task = _start_single_run(chat, inputs)
    card = await _card(chat)
    assert card["account_group_review"]["rows"] == []

    assert await _decide(chat, card, {"approved": True, "credential_ids": []}) == 200
    result = await asyncio.wait_for(task, 5)

    assert isinstance(result, SingleRunSubmission) and result.dispatched and result.workflow_run_id is not None
    assert await _run_count(chat) == before + 1
    parameters = await chat.env.database.workflow_runs.get_workflow_run_parameters(result.workflow_run_id)
    assert not ({parameter.key: value.value for parameter, value in parameters}.get("login") or "").strip()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["raised_with_run_row", "run_lookup_raised", "raised_before_run_row"])
async def test_a_single_run_whose_start_raises_keeps_its_link_only_if_a_run_may_exist(
    chat: Chat, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    async def fail_after_the_run_row_exists(_: str) -> None:
        if failure == "run_lookup_raised":
            monkeypatch.setattr(
                app.DATABASE.workflow_runs, "get_workflow_run", AsyncMock(side_effect=RuntimeError("database down"))
            )
        raise RuntimeError("executor down")

    if failure == "raised_before_run_row":
        monkeypatch.setattr(
            app.WORKFLOW_SERVICE,
            "_refuse_unusable_request_parameters",
            AsyncMock(side_effect=SkyvernHTTPException("Credential not accessible", status_code=403)),
        )
    else:
        chat.env.executor.before_queue = fail_after_the_run_row_exists
    before = await _run_count(chat)
    task = _start_single_run(chat, {"login": "cred_3"})
    card = await _card(chat)
    assert await _decide(chat, card, {"approved": True, "credential_ids": ["cred_3"]}) == 200

    result = await asyncio.wait_for(task, 5)

    restored = await _restored_review(chat)
    if failure == "raised_before_run_row":
        assert isinstance(result, AccountGroupRefusal)
        assert (result.status_code, result.dispatched) == (403, False)
        assert "workflow_run_id" not in restored["account_group_review"]
        assert await _run_count(chat) == before
    else:
        assert isinstance(result, SingleRunSubmission) and result.workflow_run_id is not None
        assert result.dispatched is None
        assert chat.env.executor.executed == [result.workflow_run_id]
        assert restored["account_group_review"]["workflow_run_id"] == result.workflow_run_id
        assert QuestionInteraction.model_validate(restored).tool_result()["dispatched"] is None


@pytest.mark.asyncio
# refused_then_turn_cleared: the turn row is written with the link, the refusal unlinks, and only then the turn clears.
@pytest.mark.parametrize("start", ["succeeds", "refused_before_run_row", "refused_then_turn_cleared"])
async def test_a_turn_that_ends_after_the_link_leaves_the_saved_card_true_to_the_run(
    chat: Chat, monkeypatch: pytest.MonkeyPatch, start: str
) -> None:
    repo = chat.env.database.workflow_params
    chat_id = chat.ctx.workflow_copilot_chat_id
    assert chat_id is not None

    async def end_the_turn_from_a_snapshot_taken_before_the_link(*_: object, **__: object) -> None:
        snapshot = await _restored_review(chat)
        if start != "refused_then_turn_cleared":
            snapshot["account_group_review"].pop("workflow_run_id")
        await _end_turn_into_history(chat, snapshot, clear_pending=start != "refused_then_turn_cleared")
        if start != "succeeds":
            raise SkyvernHTTPException("Credential not accessible", status_code=403)

    if start == "succeeds":
        chat.env.executor.before_queue = end_the_turn_from_a_snapshot_taken_before_the_link
    else:
        monkeypatch.setattr(
            app.WORKFLOW_SERVICE,
            "_refuse_unusable_request_parameters",
            end_the_turn_from_a_snapshot_taken_before_the_link,
        )
    before = await _run_count(chat)
    task = _start_single_run(chat, {"login": "cred_3"})
    card = await _card(chat)
    assert await _decide(chat, card, {"approved": True, "credential_ids": ["cred_3"]}) == 200
    result = await asyncio.wait_for(task, 5)
    if start == "refused_then_turn_cleared":
        await repo.clear_pending_ember_turn(RUN_GROUP_ORG, chat_id, "turn")

    restored = await _restored_review(chat)
    if start == "succeeds":
        assert isinstance(result, SingleRunSubmission) and result.workflow_run_id is not None
        assert restored["account_group_review"]["workflow_run_id"] == result.workflow_run_id
        assert QuestionInteraction.model_validate(restored).tool_result()["dispatched"] is not False
    else:
        assert isinstance(result, AccountGroupRefusal) and (result.status_code, result.dispatched) == (403, False)
        assert "workflow_run_id" not in restored["account_group_review"]
        assert await _run_count(chat) == before


@pytest.mark.asyncio
async def test_an_unfinished_run_of_a_version_holds_it_against_in_place_saves_from_any_chat(chat: Chat) -> None:
    async def holding(workflow_id: str) -> str | None:
        return await chat.env.database.workflow_runs.get_unfinished_run_id_on_version(
            RUN_GROUP_ORG, RUN_GROUP_WPID, workflow_id
        )

    assert await holding("wf_1") is None
    task = _start_single_run(chat, {"login": "cred_3"})
    card = await _card(chat)
    assert await _decide(chat, card, {"approved": True, "credential_ids": ["cred_3"]}) == 200
    result = await asyncio.wait_for(task, 5)
    assert isinstance(result, SingleRunSubmission) and result.workflow_run_id is not None

    assert await holding("wf_1") == result.workflow_run_id
    assert await holding("wf_other") is None
    # A paused run resumes from the definition it already loaded, so it does not hold the row.
    for status, held in [(WorkflowRunStatus.paused, False), (WorkflowRunStatus.running, True)]:
        await chat.env.database.workflow_runs.update_workflow_run(workflow_run_id=result.workflow_run_id, status=status)
        assert (await holding("wf_1") is not None) is held
    await chat.env.database.workflow_runs.update_workflow_run(
        workflow_run_id=result.workflow_run_id, status=WorkflowRunStatus.completed
    )
    assert await holding("wf_1") is None
    # A run another chat, or the Run button, started holds the version too.
    await _seed_run(chat.env, status=WorkflowRunStatus.queued, group=False)
    assert await holding("wf_1") is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["group", "single_run"])
@pytest.mark.parametrize("denied_at", ["proposal", "approval"])
@pytest.mark.parametrize("status_code", [403, 503])
async def test_a_requester_who_may_not_run_workflows_starts_nothing(
    chat: Chat, monkeypatch: pytest.MonkeyPatch, tool: str, denied_at: str, status_code: int
) -> None:
    denied = denied_at == "proposal"

    async def enforce_request_role(_: RequestPrincipal, action: str | None, __: BearerIdentityStatus | None) -> None:
        if denied and action == "workflow.run":
            raise HTTPException(status_code=status_code, detail="Forbidden")

    monkeypatch.setattr(app.AGENT_FUNCTION, "enforce_request_role", enforce_request_role)
    before = await _run_count(chat)
    task = _start(chat, ["cred_3"]) if tool == "group" else _start_single_run(chat, {"login": "cred_3"})
    if denied_at == "approval":
        card = await _card(chat)
        denied = True
        assert await _decide(chat, card, {"approved": True, "credential_ids": ["cred_3"]}) == 200

    result = await asyncio.wait_for(task, 5)

    assert isinstance(result, AccountGroupRefusal) and result.dispatched is False
    assert ("permission to run workflows" in result.error) is (status_code == 403)
    if denied_at == "proposal":
        assert chat.frames.empty()
    assert await _run_count(chat) == before
    assert await _groups_from_this_chat(chat) == 0


async def _stage_draft(
    chat: Chat,
    *,
    login_default: str | None = None,
    block_credential: str | None = None,
    connected_account: str | None = None,
    browser_profile_id: str | None = None,
    tested: bool = True,
    tested_run_id: str | None = "wr_tested",
) -> None:
    saved = await chat.env.database.workflows.get_workflow_by_permanent_id(RUN_GROUP_WPID, RUN_GROUP_ORG)
    assert saved is not None
    draft = saved.model_copy(deep=True)
    parameters = await app.WORKFLOW_SERVICE.get_workflow_parameters(workflow_id=saved.workflow_id)
    draft.workflow_definition.parameters = [
        parameter.model_copy(update={"default_value": login_default}) if parameter.key == "login" else parameter
        for parameter in parameters
    ]
    block = draft.workflow_definition.blocks[0]
    assert isinstance(block, TaskBlock)
    block.url = "https://example.com/statements"
    if browser_profile_id is not None:
        draft.browser_profile_id = browser_profile_id
    if connected_account is not None:
        draft.workflow_definition.blocks.append(
            GoogleSheetsReadBlock(
                label="read_sheet",
                output_parameter=block.output_parameter,
                spreadsheet_url="https://example.com/sheet",
                credential_id=connected_account,
            )
        )
    if block_credential is not None:
        draft.workflow_definition.parameters.append(
            CredentialParameter(
                key="portal",
                credential_parameter_id="cp_portal",
                workflow_id=saved.workflow_id,
                credential_id=block_credential,
                created_at=saved.created_at,
                modified_at=saved.modified_at,
            )
        )
    repo = chat.env.database.workflow_params
    chat_id = chat.ctx.workflow_copilot_chat_id
    assert chat_id is not None
    published = await repo.publish_ember_candidate(
        RUN_GROUP_ORG,
        chat_id,
        proposal={**draft.model_dump(mode="json"), "_copilot_yaml": workflow_to_authoring_yaml(draft)},
        owner_turn_id="turn_draft",
        canonical_fingerprint=proposal_workflow_fingerprint(saved),
        canonical_title=saved.title,
        disposition="review_tested" if tested else "review_untested",
        expected_owner_turn_id=None,
        expected_revision=None,
    )
    if tested_run_id is None:
        return
    proposal = dict(published.proposed_workflow or {})
    proposal["_copilot_proposal"] = {**proposal["_copilot_proposal"], "workflow_run_id": tested_run_id}
    await repo.update_ember_chat(RUN_GROUP_ORG, chat_id, proposed_workflow=proposal)


async def _versions(chat: Chat) -> list[int]:
    async with chat.env.database.Session() as session:
        rows = await session.scalars(
            select(WorkflowModel.version).where(WorkflowModel.workflow_permanent_id == RUN_GROUP_WPID)
        )
        return sorted(rows)


async def _chat_row(chat: Chat) -> EmberChat:
    chat_id = chat.ctx.workflow_copilot_chat_id
    assert chat_id is not None
    row = await chat.env.database.workflow_params.get_ember_chat_by_id(RUN_GROUP_ORG, chat_id)
    assert row is not None
    return row


async def _saved_draft_update(chat: Chat) -> dict[str, Any]:
    while True:
        frame = await asyncio.wait_for(chat.frames.get(), 5)
        if frame["type"] == "question_resolved" and "saved_version" in frame["interaction"]["account_group_review"]:
            return frame["interaction"]["account_group_review"]


@pytest.mark.asyncio
async def test_approving_the_run_card_saves_the_draft_once_and_runs_that_version(chat: Chat) -> None:
    await _stage_draft(chat)
    # The turn read the draft's token, as a turn that picks up an earlier turn's draft does.
    chat.ctx.proposal_owner_turn_id, chat.ctx.proposal_revision = "turn_draft", 1
    auto_accept_before = (await _chat_row(chat)).auto_accept
    before = await _run_count(chat)
    task = _start_single_run(chat, {"login": "cred_3", "note": "May"})
    card = await _card(chat)
    review = card["account_group_review"]
    assert review["saves_draft"] is True and review["draft_tested"] is True
    assert review["tested_workflow_run_id"] == "wr_tested"
    assert (review["proposal_owner_turn_id"], review["proposal_revision"]) == ("turn_draft", 1)
    assert await _versions(chat) == [1]

    assert await _decide(chat, card, {"approved": True, "credential_ids": ["cred_3"]}) == 200
    result = await asyncio.wait_for(task, 5)

    assert isinstance(result, SingleRunSubmission) and result.dispatched is True and result.saved_version == 2
    assert await _versions(chat) == [1, 2]
    assert await _run_count(chat) == before + 1
    assert result.workflow_run_id is not None
    run = await chat.env.database.workflow_runs.get_workflow_run(result.workflow_run_id, organization_id=RUN_GROUP_ORG)
    saved = await chat.env.database.workflows.get_workflow_by_permanent_id(RUN_GROUP_WPID, RUN_GROUP_ORG)
    assert run is not None and saved is not None and run.workflow_id == saved.workflow_id
    block = saved.workflow_definition.blocks[0]
    assert isinstance(block, TaskBlock) and block.url == "https://example.com/statements"
    row = await _chat_row(chat)
    assert row.proposed_workflow is None and row.auto_accept == auto_accept_before
    restored = (await _restored_review(chat))["account_group_review"]
    assert (restored["saved_version"], restored["run_started"], restored["workflow_run_id"]) == (
        2,
        True,
        result.workflow_run_id,
    )


async def _url_of(chat: Chat, workflow_id: str) -> str | None:
    workflow = await chat.env.database.workflows.get_workflow(workflow_id, RUN_GROUP_ORG)
    assert workflow is not None
    block = workflow.workflow_definition.blocks[0]
    assert isinstance(block, TaskBlock)
    return block.url


async def _write_canonical_in_place(chat: Chat, workflow_id: str, url: str) -> None:
    workflow = await chat.env.database.workflows.get_workflow(workflow_id, RUN_GROUP_ORG)
    assert workflow is not None
    definition = workflow.workflow_definition.model_copy(deep=True)
    block = definition.blocks[0]
    assert isinstance(block, TaskBlock)
    block.url = url
    await app.WORKFLOW_SERVICE.update_workflow_definition(
        workflow_id=workflow_id, organization_id=RUN_GROUP_ORG, workflow_definition=definition
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("auto_accept", [False, True], ids=["manual", "auto_accept"])
@pytest.mark.parametrize(
    "case",
    [
        "run_started",
        "run_finished",
        "dispatch_refused",
        "receipt_failed",
        "adoption_failed",
        "degraded_write",
        "degraded_write_interrupted",
    ],
)
async def test_an_edit_after_the_run_card_save_waits_for_accept_and_turn_end_keeps_the_saved_version(
    chat: Chat, monkeypatch: pytest.MonkeyPatch, auto_accept: bool, case: str
) -> None:
    original = await chat.env.database.workflows.get_workflow_by_permanent_id(RUN_GROUP_WPID, RUN_GROUP_ORG)
    assert original is not None
    chat_id = chat.ctx.workflow_copilot_chat_id
    assert chat_id is not None
    await _stage_draft(chat)
    chat.ctx.proposal_owner_turn_id, chat.ctx.proposal_revision = "turn_draft", 1
    await chat.env.database.workflow_params.update_ember_chat(RUN_GROUP_ORG, chat_id, auto_accept=auto_accept)
    if case == "dispatch_refused":
        monkeypatch.setattr(
            app.WORKFLOW_SERVICE,
            "_refuse_unusable_request_parameters",
            AsyncMock(side_effect=[None, SkyvernHTTPException("Credential not accessible", status_code=403)]),
        )
    elif case == "receipt_failed":
        monkeypatch.setattr(
            chat.env.database.workflow_params,
            "record_ember_single_run_save",
            AsyncMock(side_effect=RuntimeError("down")),
        )
    elif case == "adoption_failed":
        monkeypatch.setattr(account_groups, "adopt_stored_workflow_candidate", AsyncMock(return_value="read_failed"))
    task = _start_single_run(chat, {"login": "cred_3"})
    assert await _decide(chat, await _card(chat), {"approved": True, "credential_ids": ["cred_3"]}) == 200
    result = await asyncio.wait_for(task, 5)
    saved = await chat.env.database.workflows.get_workflow_by_permanent_id(RUN_GROUP_WPID, RUN_GROUP_ORG)
    assert isinstance(result, SingleRunSubmission) and saved is not None and result.saved_version == saved.version == 2
    assert result.dispatched is (case not in ("dispatch_refused", "receipt_failed"))
    if case == "run_finished":
        async with chat.env.database.Session() as session:
            await session.execute(
                update(WorkflowRunModel)
                .where(WorkflowRunModel.workflow_run_id == result.workflow_run_id)
                .values(status=WorkflowRunStatus.completed)
            )
            await session.commit()

    chat.ctx.proposal_adoptions_seen_by_model = chat.ctx.proposal_adoptions
    edited = await workflow_update._update_workflow(
        {
            "workflow_yaml": chat.ctx.workflow_yaml.replace(
                "https://example.com/statements", "https://example.com/invoices"
            )
        },
        chat.ctx,
    )
    assert edited["ok"], edited
    workflow_update._record_workflow_update_result(chat.ctx, edited)
    if case.startswith("degraded_write"):
        await _write_canonical_in_place(chat, saved.workflow_id, "https://example.com/degraded")
        chat.ctx.workflow_persisted = True
    if case == "degraded_write_interrupted":
        current = await chat.env.database.workflows.get_workflow(saved.workflow_id, RUN_GROUP_ORG)
        assert current is not None
        await chat.env.database.workflow_params.record_pending_ember_turn_canonical_write(
            RUN_GROUP_ORG, chat_id, "turn", workflow_content_fingerprint(current.model_dump(mode="json"))
        )
        row = await _chat_row(chat)
        await routes._recover_interrupted_ember_turn(row, RUN_GROUP_ORG, row.pending_turns["turn"])
    else:
        turn_end = agent_module._make_agent_result(
            chat.ctx,
            user_response="Edited the statement URL.",
            updated_workflow=chat.ctx.last_workflow,
            workflow_yaml=chat.ctx.last_workflow_yaml,
            workflow_was_persisted=chat.ctx.workflow_persisted,
            has_staged_proposal=chat.ctx.has_staged_proposal,
            staged_workflow_yaml=chat.ctx.staged_workflow_yaml,
            staged_workflow=chat.ctx.staged_workflow,
            proposal_disposition="auto_applicable" if auto_accept else "review_untested",
            turn_id="turn",
            narrative_payload=agent_module._build_narrative_payload(
                chat.ctx, terminal="response", terminal_message="Edited the statement URL.", narrative_summary=None
            ),
        )
        await routes._finalise_normal_turn(
            stream=SimpleNamespace(send=AsyncMock(return_value=True), is_disconnected=AsyncMock(return_value=False)),
            chat=await _chat_row(chat),
            organization_id=RUN_GROUP_ORG,
            original_workflow=original,
            chat_request=EmberChatRequest(
                workflow_id=original.workflow_id,
                workflow_permanent_id=RUN_GROUP_WPID,
                workflow_copilot_chat_id=chat_id,
                message="Run it now",
                workflow_yaml="",
            ),
            agent_result=turn_end,
            turn_id="turn",
        )

    assert await _versions(chat) == [1, 2]
    latest = await chat.env.database.workflows.get_workflow_by_permanent_id(RUN_GROUP_WPID, RUN_GROUP_ORG)
    assert latest is not None and latest.workflow_id == saved.workflow_id
    assert await _url_of(chat, saved.workflow_id) == "https://example.com/statements"
    untouched = await chat.env.database.workflows.get_workflow(original.workflow_id, RUN_GROUP_ORG)
    assert untouched is not None and untouched.modified_at == original.modified_at
    original_block = original.workflow_definition.blocks[0]
    assert isinstance(original_block, TaskBlock) and await _url_of(chat, original.workflow_id) == original_block.url
    proposal = (await _chat_row(chat)).proposed_workflow
    metadata = ember_proposal_metadata(proposal)
    assert proposal is not None and metadata is not None and metadata.owner_turn_id == "turn"
    draft_block = Workflow.model_validate(proposal).workflow_definition.blocks[0]
    assert isinstance(draft_block, TaskBlock) and draft_block.url == "https://example.com/invoices"
    # A rollback rewrites the row with explicit empty browser settings, so only an untouched row keeps its fingerprint.
    if not case.startswith("degraded_write"):
        assert proposal_workflow_fingerprint_matches(latest, metadata.canonical_fingerprint)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    ["parameter_default", "fixed_credential", "connected_account", "browser_profile", "non_string_credential"],
)
async def test_a_draft_that_needs_accept_shows_no_card_and_saves_nothing(chat: Chat, change: str) -> None:
    await _stage_draft(
        chat,
        login_default="cred_3" if change == "parameter_default" else None,
        block_credential="cred_2" if change == "fixed_credential" else None,
        connected_account="goac_other" if change == "connected_account" else None,
        browser_profile_id="bp_other" if change == "browser_profile" else None,
    )
    inputs: dict[str, JsonValue] = {"login": 123} if change == "non_string_credential" else {}

    result = await asyncio.wait_for(_start_single_run(chat, inputs), 5)

    assert isinstance(result, AccountGroupRefusal) and result.dispatched is False
    if change != "non_string_credential":
        assert "Nothing was started" in result.error and "accepting it" in result.error
    assert chat.frames.empty()
    assert await _versions(chat) == [1]
    assert ember_proposal_metadata((await _chat_row(chat)).proposed_workflow) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("draft_primary", "draft_fallbacks"),
    [("cred_b", ["cred_a"]), ("cred_a", []), ("cred_a", ["cred_b", "cred_c"])],
)
async def test_reordering_or_moving_a_fallback_login_counts_as_a_binding_change(
    chat: Chat, draft_primary: str, draft_fallbacks: list[str]
) -> None:
    saved = await chat.env.database.workflows.get_workflow_by_permanent_id(RUN_GROUP_WPID, RUN_GROUP_ORG)
    assert saved is not None

    def with_portal(primary: str, fallbacks: list[str]) -> Workflow:
        workflow = saved.model_copy(deep=True)
        workflow.workflow_definition.parameters.append(
            CredentialParameter(
                key="portal",
                credential_parameter_id="cp_portal",
                workflow_id=saved.workflow_id,
                credential_id=primary,
                fallback_credential_ids=fallbacks,
                created_at=saved.created_at,
                modified_at=saved.modified_at,
            )
        )
        return workflow

    base = account_groups._credential_bindings(with_portal("cred_a", ["cred_b"]))

    assert base == account_groups._credential_bindings(with_portal("cred_a", ["cred_b"]))
    assert base != account_groups._credential_bindings(with_portal(draft_primary, draft_fallbacks))


@pytest.mark.asyncio
async def test_changing_the_default_a_connected_account_field_reads_counts_as_a_binding_change(chat: Chat) -> None:
    saved = await chat.env.database.workflows.get_workflow_by_permanent_id(RUN_GROUP_WPID, RUN_GROUP_ORG)
    assert saved is not None
    block = saved.workflow_definition.blocks[0]
    assert isinstance(block, TaskBlock)

    def with_account_default(default: str) -> Workflow:
        workflow = saved.model_copy(deep=True)
        workflow.workflow_definition.parameters.append(
            WorkflowParameter(
                key="account",
                workflow_parameter_id="wp_account",
                workflow_parameter_type=WorkflowParameterType.STRING,
                workflow_id=saved.workflow_id,
                default_value=default,
                created_at=saved.created_at,
                modified_at=saved.modified_at,
            )
        )
        workflow.workflow_definition.blocks.append(
            GoogleSheetsReadBlock(
                label="read_sheet",
                output_parameter=block.output_parameter,
                spreadsheet_url="https://example.com/sheet",
                credential_id="{{ account }}",
            )
        )
        return workflow

    base = account_groups._credential_bindings(with_account_default("goac_a"))

    assert base == account_groups._credential_bindings(with_account_default("goac_a"))
    assert base != account_groups._credential_bindings(with_account_default("goac_b"))


@pytest.mark.asyncio
async def test_changing_the_default_a_credential_parameter_names_counts_as_a_binding_change(chat: Chat) -> None:
    saved = await chat.env.database.workflows.get_workflow_by_permanent_id(RUN_GROUP_WPID, RUN_GROUP_ORG)
    assert saved is not None

    def with_login_default(default: str, *, indirect: bool = True) -> Workflow:
        workflow = saved.model_copy(deep=True)
        workflow.workflow_definition.parameters += [
            WorkflowParameter(
                key="account_param",
                workflow_parameter_id="wp_account",
                workflow_parameter_type=WorkflowParameterType.STRING,
                workflow_id=saved.workflow_id,
                default_value=default,
                created_at=saved.created_at,
                modified_at=saved.modified_at,
            ),
            CredentialParameter(
                key="portal",
                credential_parameter_id="cp_portal",
                workflow_id=saved.workflow_id,
                credential_id="account_param" if indirect else default,
                created_at=saved.created_at,
                modified_at=saved.modified_at,
            ),
        ]
        return workflow

    base = account_groups._credential_bindings(with_login_default("cred_a"))

    assert base != account_groups._credential_bindings(with_login_default("cred_b"))
    assert base == account_groups._credential_bindings(with_login_default("cred_a", indirect=False))


@pytest.mark.asyncio
@pytest.mark.parametrize("vault", ["onepassword", "azure"])
async def test_changing_a_vault_login_parameter_counts_as_a_binding_change(chat: Chat, vault: str) -> None:
    saved = await chat.env.database.workflows.get_workflow_by_permanent_id(RUN_GROUP_WPID, RUN_GROUP_ORG)
    assert saved is not None

    def with_vault_login(item: str, *, parameter_id: str = "vp_1") -> Workflow:
        workflow = saved.model_copy(deep=True)
        common = {"workflow_id": saved.workflow_id, "created_at": saved.created_at, "modified_at": saved.modified_at}
        workflow.workflow_definition.parameters.append(
            OnePasswordCredentialParameter(
                key="vault_login",
                onepassword_credential_parameter_id=parameter_id,
                vault_id="v",
                item_id=item,
                **common,
            )
            if vault == "onepassword"
            else AzureVaultCredentialParameter(
                key="vault_login",
                azure_vault_credential_parameter_id=parameter_id,
                vault_name="v",
                username_key=item,
                password_key="pw",
                **common,
            )
        )
        return workflow

    base = account_groups._credential_bindings(with_vault_login("item_a"))

    assert base == account_groups._credential_bindings(with_vault_login("item_a", parameter_id="vp_regenerated"))
    assert base != account_groups._credential_bindings(with_vault_login("item_b"))

    def with_templated_vault_login(default: str) -> Workflow:
        workflow = with_vault_login("{{ account }}")
        workflow.workflow_definition.parameters.append(
            WorkflowParameter(
                key="account",
                workflow_parameter_id="wp_account",
                workflow_parameter_type=WorkflowParameterType.STRING,
                workflow_id=saved.workflow_id,
                default_value=default,
                created_at=saved.created_at,
                modified_at=saved.modified_at,
            )
        )
        return workflow

    templated = account_groups._credential_bindings(with_templated_vault_login("item_a"))

    assert templated == account_groups._credential_bindings(with_templated_vault_login("item_a"))
    assert templated != account_groups._credential_bindings(with_templated_vault_login("item_b"))


@pytest.mark.asyncio
@pytest.mark.parametrize("input_key", ["profile_segment", "账户"])
async def test_changing_the_default_a_browser_profile_key_reads_counts_as_a_binding_change(
    chat: Chat, input_key: str
) -> None:
    saved = await chat.env.database.workflows.get_workflow_by_permanent_id(RUN_GROUP_WPID, RUN_GROUP_ORG)
    assert saved is not None

    def with_profile_segment(default: str) -> Workflow:
        workflow = saved.model_copy(deep=True, update={"browser_profile_key": f"{{{{ {input_key} }}}}"})
        workflow.workflow_definition.parameters.append(
            WorkflowParameter(
                key=input_key,
                workflow_parameter_id="wp_segment",
                workflow_parameter_type=WorkflowParameterType.STRING,
                workflow_id=saved.workflow_id,
                default_value=default,
                created_at=saved.created_at,
                modified_at=saved.modified_at,
            )
        )
        return workflow

    base = account_groups._credential_bindings(with_profile_segment("team_a"))

    assert base == account_groups._credential_bindings(with_profile_segment("team_a"))
    assert base != account_groups._credential_bindings(with_profile_segment("team_b"))


@pytest.mark.asyncio
@pytest.mark.parametrize("switch", ["persist_browser_session", "reuse_browser_session"])
async def test_turning_on_browser_memory_counts_as_a_binding_change(chat: Chat, switch: str) -> None:
    saved = await chat.env.database.workflows.get_workflow_by_permanent_id(RUN_GROUP_WPID, RUN_GROUP_ORG)
    assert saved is not None
    assert not saved.persist_browser_session and not saved.reuse_browser_session
    draft = saved.model_copy(deep=True, update={switch: True})

    assert account_groups._credential_bindings(saved) != account_groups._credential_bindings(draft)


async def _accept(chat: Chat, revision: int = 1) -> None:
    chat_id = chat.ctx.workflow_copilot_chat_id
    assert chat_id is not None
    with as_requester(ORG_KEY):
        await routes.ember_apply_proposed_workflow(
            EmberApplyProposedWorkflowRequest(
                workflow_copilot_chat_id=chat_id, owner_turn_id="turn_draft", revision=revision
            ),
            chat.env.organization,
        )


async def _restage(chat: Chat) -> None:
    row = await _chat_row(chat)
    metadata = ember_proposal_metadata(row.proposed_workflow)
    assert metadata is not None and row.proposed_workflow is not None
    await chat.env.database.workflow_params.publish_ember_candidate(
        RUN_GROUP_ORG,
        row.workflow_copilot_chat_id,
        proposal={key: value for key, value in row.proposed_workflow.items() if key != "_copilot_proposal"},
        owner_turn_id="turn_draft",
        canonical_fingerprint=metadata.canonical_fingerprint,
        canonical_title=metadata.canonical_title,
        disposition="review_untested",
        expected_owner_turn_id="turn_draft",
        expected_revision=1,
    )


async def _run_of(chat: Chat, result: SingleRunSubmission | AccountGroupRefusal) -> tuple[str, str, int]:
    assert isinstance(result, SingleRunSubmission) and result.dispatched is True and result.workflow_run_id
    run = await chat.env.database.workflow_runs.get_workflow_run(result.workflow_run_id, organization_id=RUN_GROUP_ORG)
    saved = await chat.env.database.workflows.get_workflow_by_permanent_id(RUN_GROUP_WPID, RUN_GROUP_ORG)
    assert run is not None and saved is not None
    return run.workflow_id, saved.workflow_id, saved.version


@pytest.mark.asyncio
async def test_a_login_change_saved_by_accept_then_runs_on_the_accepted_version(chat: Chat) -> None:
    await _stage_draft(chat, login_default="cred_3")
    refused = await asyncio.wait_for(_start_single_run(chat, {"login": "cred_3"}), 5)
    assert isinstance(refused, AccountGroupRefusal) and await _versions(chat) == [1]
    before = await _run_count(chat)

    await _accept(chat)
    task = _start_single_run(chat, {"login": "cred_3"})
    card = await _card(chat)
    assert "saves_draft" not in card["account_group_review"]
    assert await _decide(chat, card, {"approved": True, "credential_ids": ["cred_3"]}) == 200
    result = await asyncio.wait_for(task, 5)

    run_workflow_id, saved_workflow_id, version = await _run_of(chat, result)
    assert (run_workflow_id, version) == (saved_workflow_id, 2)
    assert await _versions(chat) == [1, 2] and await _run_count(chat) == before + 1


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["while_pending", "after_approval", "after_a_declined_card"])
async def test_accept_while_the_draft_run_card_waits_runs_the_accepted_version_without_another_save(
    chat: Chat, case: str
) -> None:
    await _stage_draft(chat)
    before = await _run_count(chat)
    if case == "after_a_declined_card":
        declined = _start_single_run(chat, {"login": "cred_3"})
        assert await _decide(chat, await _card(chat), {"approved": False}) == 200
        await asyncio.wait_for(declined, 5)
    task = _start_single_run(chat, {"login": "cred_3"})
    card = await _card(chat)
    approval = {"approved": True, "credential_ids": ["cred_3"]}
    if case == "after_approval":
        # The approved card's dispatch waits on this lock, so Accept lands between the approval and the save.
        async with chat.ctx.proposal_mutation_lock:
            assert await _decide(chat, card, approval) == 200
            await _accept(chat)
    else:
        await _accept(chat)
        assert await _decide(chat, card, approval) == 200

    result = await asyncio.wait_for(task, 5)

    run_workflow_id, saved_workflow_id, version = await _run_of(chat, result)
    assert (run_workflow_id, version) == (saved_workflow_id, 2)
    assert isinstance(result, SingleRunSubmission) and result.saved_version == 2
    assert await _versions(chat) == [1, 2] and await _run_count(chat) == before + 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "restaged_then_accepted",
        "edited_in_place_after_accept",
        "rewritten_before_receipt",
        "another_chat_saved",
        "receipt_not_written",
    ],
)
async def test_accept_of_anything_but_the_reviewed_draft_refuses_the_waiting_run_card(
    chat: Chat, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    await _stage_draft(chat)
    before = await _run_count(chat)
    task = _start_single_run(chat, {"login": "cred_3"})
    card = await _card(chat)
    if case == "restaged_then_accepted":
        await _restage(chat)
        await _accept(chat, revision=2)
    else:
        if case == "receipt_not_written":
            monkeypatch.setattr(
                chat.env.database.workflow_params,
                "record_ember_draft_acceptance",
                AsyncMock(side_effect=RuntimeError("down")),
            )
        elif case == "rewritten_before_receipt":
            clear_candidate = chat.env.database.workflow_params.clear_ember_candidate

            async def clear_then_rewrite(*args: Any, **kwargs: Any) -> Any:
                cleared = await clear_candidate(*args, **kwargs)
                latest = await chat.env.database.workflows.get_workflow_by_permanent_id(RUN_GROUP_WPID, RUN_GROUP_ORG)
                assert latest is not None
                await _write_canonical_in_place(chat, latest.workflow_id, "https://example.com/other-chat")
                return cleared

            monkeypatch.setattr(chat.env.database.workflow_params, "clear_ember_candidate", clear_then_rewrite)
        await _accept(chat)
        if case == "edited_in_place_after_accept":
            await _edit_in_place(chat, version=2)
        elif case == "another_chat_saved":
            await _add_version(chat, "wf_3", 3)
    versions = await _versions(chat)

    assert await _decide(chat, card, {"approved": True, "credential_ids": ["cred_3"]}) == 200
    result = await asyncio.wait_for(task, 5)

    assert isinstance(result, AccountGroupRefusal) and result.dispatched is False
    assert await _versions(chat) == versions and await _run_count(chat) == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case",
    [
        "decline",
        "update_role_denied",
        "run_role_denied",
        "folder_denied",
        "restaged_while_waiting",
        "rejected_while_waiting",
    ],
)
async def test_a_declined_or_stale_draft_run_card_saves_and_starts_nothing(
    chat: Chat, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    await _stage_draft(chat)
    before = await _run_count(chat)
    task = _start_single_run(chat, {"login": "cred_3"})
    card = await _card(chat)
    decision: dict[str, Any] = {"approved": True, "credential_ids": ["cred_3"]}
    chat_id = chat.ctx.workflow_copilot_chat_id
    assert chat_id is not None
    if case == "decline":
        decision = {"approved": False}
    elif case == "update_role_denied":

        async def deny_update(_: RequestPrincipal, action: str | None, __: BearerIdentityStatus | None) -> None:
            if action == "workflow.update":
                raise HTTPException(status_code=403, detail="Forbidden")

        monkeypatch.setattr(app.AGENT_FUNCTION, "enforce_request_role", deny_update)
    elif case == "folder_denied":
        monkeypatch.setattr(
            app.AGENT_FUNCTION, "enforce_folder_access", AsyncMock(side_effect=HTTPException(status_code=403))
        )
    elif case == "run_role_denied":

        async def deny_run(_: RequestPrincipal, action: str | None, __: BearerIdentityStatus | None) -> None:
            if action == "workflow.run":
                raise HTTPException(status_code=403, detail="Forbidden")

        monkeypatch.setattr(app.AGENT_FUNCTION, "enforce_request_role", deny_run)
    elif case == "restaged_while_waiting":
        await _restage(chat)
    elif case == "rejected_while_waiting":
        await chat.env.database.workflow_params.clear_ember_candidate(
            organization_id=RUN_GROUP_ORG,
            workflow_copilot_chat_id=chat_id,
            expected_owner_turn_id="turn_draft",
            expected_revision=1,
        )
    versions_before_decision = await _versions(chat)

    assert await _decide(chat, card, decision) == 200
    result = await asyncio.wait_for(task, 5)

    assert result.dispatched is False
    assert await _versions(chat) == versions_before_decision
    assert await _run_count(chat) == before
    if case in ("decline", "update_role_denied", "run_role_denied", "folder_denied"):
        assert ember_proposal_metadata((await _chat_row(chat)).proposed_workflow) is not None
    if case in ("update_role_denied", "folder_denied"):
        assert isinstance(result, AccountGroupRefusal) and "permission to save" in result.error
    if case == "run_role_denied":
        assert isinstance(result, AccountGroupRefusal) and "permission to run workflows" in result.error
    if case == "rejected_while_waiting":
        assert isinstance(result, AccountGroupRefusal) and "rejected" in result.error
        assert "updated after the review" not in result.error


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", ["audit", "receipt", "start_refused", "start_raised", "start_unconfirmed", "rewritten_in_place"]
)
async def test_a_draft_saved_from_the_run_card_reports_its_version_when_the_run_does_not_start(
    chat: Chat, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    await _stage_draft(chat)
    if failure == "start_raised":
        monkeypatch.setattr(
            account_groups.workflow_service, "run_workflow", AsyncMock(side_effect=RuntimeError("service down"))
        )
    elif failure == "rewritten_in_place":
        record_save = chat.env.database.workflow_params.record_ember_single_run_save

        async def record_then_rewrite(*args: Any, **kwargs: Any) -> Any:
            recorded = await record_save(*args, **kwargs)
            await _write_canonical_in_place(chat, kwargs["saved_workflow_id"], "https://example.com/other-chat")
            return recorded

        monkeypatch.setattr(chat.env.database.workflow_params, "record_ember_single_run_save", record_then_rewrite)
    elif failure == "audit":
        monkeypatch.setattr(app.AGENT_FUNCTION, "record_audit_event", AsyncMock(side_effect=RuntimeError("down")))
    elif failure == "receipt":
        monkeypatch.setattr(
            chat.env.database.workflow_params,
            "record_ember_single_run_save",
            AsyncMock(side_effect=RuntimeError("down")),
        )
    elif failure == "start_refused":
        monkeypatch.setattr(
            app.WORKFLOW_SERVICE,
            "_refuse_unusable_request_parameters",
            AsyncMock(side_effect=[None, SkyvernHTTPException("Credential not accessible", status_code=403)]),
        )
    else:

        async def executor_down(_: str) -> None:
            raise RuntimeError("executor down")

        chat.env.executor.before_queue = executor_down
    before = await _run_count(chat)
    task = _start_single_run(chat, {"login": "cred_3"})
    card = await _card(chat)
    assert await _decide(chat, card, {"approved": True, "credential_ids": ["cred_3"]}) == 200

    result = await asyncio.wait_for(task, 5)

    assert isinstance(result, SingleRunSubmission) and result.saved_version == 2
    assert result.error is not None and "version 2" in result.error
    assert await _versions(chat) == [1, 2]
    if failure == "start_unconfirmed":
        assert result.dispatched is None and await _run_count(chat) == before + 1
    else:
        assert result.dispatched is False and await _run_count(chat) == before
    resolved = await _saved_draft_update(chat)
    assert resolved["saved_version"] == 2 and "run_started" not in resolved


@pytest.mark.asyncio
async def test_a_draft_run_card_cancelled_after_approval_still_reports_and_saves_once(
    chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _stage_draft(chat)
    accept = account_groups.accept_ember_proposal
    tasks: list[asyncio.Task[SingleRunSubmission | AccountGroupRefusal]] = []

    async def accept_then_cancel_the_tool_call(*args: Any, **kwargs: Any) -> tuple[Workflow, tuple[str, ...]]:
        saved = await accept(*args, **kwargs)
        tasks[0].cancel()
        return saved

    monkeypatch.setattr(account_groups, "accept_ember_proposal", accept_then_cancel_the_tool_call)
    tasks.append(_start_single_run(chat, {"login": "cred_3"}))
    card = await _card(chat)
    assert await _decide(chat, card, {"approved": True, "credential_ids": ["cred_3"]}) == 200
    with pytest.raises(asyncio.CancelledError):
        await tasks[0]

    resolved = await _saved_draft_update(chat)

    assert resolved["saved_version"] == 2 and resolved["run_started"] is True
    retry = _start_single_run(chat, {"login": "cred_3"})
    retry_card = await _card(chat)
    assert "saves_draft" not in retry_card["account_group_review"]
    assert await _decide(chat, retry_card, {"approved": False}) == 200
    await asyncio.wait_for(retry, 5)
    assert await _versions(chat) == [1, 2]


@pytest.mark.asyncio
async def test_a_draft_saved_after_the_turn_ended_is_recorded_in_the_saved_history(
    chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _stage_draft(chat)
    accept = account_groups.accept_ember_proposal

    async def accept_then_end_the_turn(*args: Any, **kwargs: Any) -> tuple[Workflow, tuple[str, ...]]:
        saved = await accept(*args, **kwargs)
        await _end_turn_into_history(chat, await _restored_review(chat))
        return saved

    monkeypatch.setattr(account_groups, "accept_ember_proposal", accept_then_end_the_turn)
    task = _start_single_run(chat, {"login": "cred_3"})
    card = await _card(chat)
    assert await _decide(chat, card, {"approved": True, "credential_ids": ["cred_3"]}) == 200
    await asyncio.wait_for(task, 5)

    assert await _versions(chat) == [1, 2]
    assert (await _restored_review(chat))["account_group_review"]["saved_version"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("tested", [True, False])
async def test_the_run_card_says_tested_from_the_proposal_disposition_without_a_recorded_run(
    chat: Chat, tested: bool
) -> None:
    await _stage_draft(chat, tested=tested, tested_run_id=None)
    chat.ctx.proposal_owner_turn_id, chat.ctx.proposal_revision = "turn_draft", 1
    task = _start_single_run(chat, {"login": "cred_3"})
    card = await _card(chat)
    review = card["account_group_review"]

    assert review["saves_draft"] is True
    assert review.get("draft_tested", False) is tested
    assert "tested_workflow_run_id" not in review
    assert await _decide(chat, card, {"approved": False}) == 200
    await asyncio.wait_for(task, 5)
    assert await _versions(chat) == [1]


@pytest.mark.asyncio
async def test_group_schedule_and_run_refusals_state_the_same_fact_about_an_unsaved_change(chat: Chat) -> None:
    chat.ctx.has_staged_proposal = True
    run = await asyncio.wait_for(_start_single_run(chat, {"login": "cred_3"}), 5)
    group = await asyncio.wait_for(_start(chat, ["cred_1"]), 5)
    schedule = await mcp_hooks._create_workflow_schedule_pre_hook({}, chat.ctx)

    assert isinstance(run, AccountGroupRefusal) and isinstance(group, AccountGroupRefusal) and schedule is not None
    for error in (run.error, group.error, schedule["error"]):
        assert error.endswith(mcp_hooks.PENDING_PROPOSAL_FACT)
        assert "auto-accept" not in error


STOP_RULE = "Each run checks this account's credits before it starts, and its steps check again while it runs."


def _metered(monkeypatch: pytest.MonkeyPatch) -> None:
    usage = EmberOrganizationUsage(plan_tier="pro", remaining_credits=500)
    monkeypatch.setattr(app.AGENT_FUNCTION, "get_organization_usage_quota", AsyncMock(return_value=usage))
    monkeypatch.setattr(app.AGENT_FUNCTION, "ember_run_stop_rule", AsyncMock(return_value=STOP_RULE))


async def _save_blocks_with_finally(chat: Chat) -> None:
    confirm, wrapup = (
        TaskBlock(label=label, url="https://example.com", output_parameter=make_block_output_parameter(label))
        for label in ("confirm", "wrapup")
    )
    definition = run_group_definition(run_group_task_block(), confirm, wrapup, finally_block_label="wrapup")
    async with chat.env.database.Session() as session:
        await session.execute(
            update(WorkflowModel).where(WorkflowModel.workflow_id == "wf_1").values(workflow_definition=definition)
        )
        await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("blocks", "completed"),
    [
        ((("login", "completed", None), ("confirm", "completed", None), ("wrapup", "failed", None)), 2),
        ((("login", "completed", None),), 1),
        ((("login", "completed", None), ("login", "completed", None)), 1),
    ],
    ids=["whole_workflow", "partial", "retried_block"],
)
async def test_the_run_card_and_its_result_report_the_cost_of_the_versions_latest_completed_run(
    chat: Chat,
    monkeypatch: pytest.MonkeyPatch,
    blocks: tuple[tuple[str, str, str | None], ...],
    completed: int,
) -> None:
    _metered(monkeypatch)
    register_secret_scrub_value(chat.ctx, SECRET)
    await _save_blocks_with_finally(chat)
    run_id = await _seed_run(chat.env, blocks=blocks, group=False, credits=(30, 12), note=f"ref {SECRET}")

    task = _start_single_run(chat, {"note": "May", "login": "cred_3"})
    card = await _card(chat)
    review = card["account_group_review"]
    cost = review["cost"]

    assert cost == {
        "runs_to_start": 1,
        "based_on_run_id": run_id,
        "based_on_credits": 42,
        "blocks_completed": completed,
        "blocks_total": 2,
        "balance_credits": 500,
        "stop_rule": STOP_RULE,
    } | ({"estimate_from_one_run": 42} if completed == 2 else {})
    assert review["based_on_inputs"] == {
        "login": REDACTED_SECRET_PLACEHOLDER,
        "note": f"ref {REDACTED_SECRET_PLACEHOLDER}",
    }
    assert "cred_1" not in to_json(review).decode() and SECRET not in to_json(review).decode()
    assert await _decide(chat, card, {"approved": True, "credential_ids": ["cred_3"]}) == 200
    result = await asyncio.wait_for(task, 5)
    assert isinstance(result, SingleRunSubmission) and result.dispatched
    assert result.cost is not None and result.cost.model_dump(mode="json") == cost
    assert "based_on_inputs" not in result.model_dump_json() and "ref " not in result.model_dump_json()
    assert (await _restored_review(chat))["account_group_review"]["cost"] == cost


@pytest.mark.asyncio
@pytest.mark.parametrize("quota", ["note", "unreadable"])
async def test_an_account_whose_credits_are_not_tracked_sees_no_credit_numbers(
    chat: Chat, monkeypatch: pytest.MonkeyPatch, quota: str
) -> None:
    run_id = await _seed_run(chat.env, group=False, credits=(30, 12))
    note = "Custom enterprise billing, so credit counters do not apply."
    monkeypatch.setattr(
        app.AGENT_FUNCTION,
        "get_organization_usage_quota",
        AsyncMock(return_value=EmberOrganizationUsage(remaining_credits=0, credits_note=note))
        if quota == "note"
        else AsyncMock(side_effect=RuntimeError("billing read failed")),
    )

    task = _start(chat, ["cred_2", "cred_3"])
    card = await _card(chat)
    cost = card["account_group_review"]["cost"]

    assert cost == {
        "based_on_run_id": run_id,
        "credits_note": note if quota == "note" else account_groups._QUOTA_UNREADABLE_NOTE,
    }
    assert card["account_group_review"]["based_on_inputs"] == {"login": REDACTED_SECRET_PLACEHOLDER}
    assert await _decide(chat, card, {"approved": True, "credential_ids": ["cred_2"]}) == 200
    result = await asyncio.wait_for(task, 5)
    assert isinstance(result, AccountGroupSubmission) and result.cost is not None
    assert result.cost.model_dump(mode="json") == cost
    assert "based_on_inputs" not in result.model_dump_json()


@pytest.mark.asyncio
async def test_a_draft_card_reports_its_tested_run_with_no_estimate_when_that_run_failed(
    chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    _metered(monkeypatch)
    run_id = await _seed_run(chat.env, group=False, status=WorkflowRunStatus.failed, credits=(5, 0))
    await _stage_draft(chat, tested_run_id=run_id)
    chat.ctx.proposal_owner_turn_id, chat.ctx.proposal_revision = "turn_draft", 1

    task = _start_single_run(chat, {"login": "cred_1"})
    card = await _card(chat)
    cost = card["account_group_review"]["cost"]

    assert cost == {
        "runs_to_start": 1,
        "based_on_run_id": run_id,
        "based_on_credits": 5,
        "blocks_completed": 1,
        "blocks_total": 1,
        "balance_credits": 500,
        "stop_rule": STOP_RULE,
    }
    assert await _decide(chat, card, {"approved": False}) == 200
    result = await asyncio.wait_for(task, 5)
    assert isinstance(result, SingleRunSubmission) and result.cost is not None
    assert result.cost.model_dump(mode="json") == {
        key: value for key, value in cost.items() if key not in ("runs_to_start", "estimate_from_one_run")
    }


@pytest.mark.asyncio
async def test_the_group_card_carries_the_single_run_facts_and_its_result_counts_the_approved_runs(
    chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    _metered(monkeypatch)
    await _seed_run(chat.env, group=False, credits=(30, 12))
    single = _start_single_run(chat, {"login": "cred_1"})
    single_card = await _card(chat)
    assert await _decide(chat, single_card, {"approved": False}) == 200
    await asyncio.wait_for(single, 5)

    group = _start(chat, ["cred_1", "cred_2", "cred_3"])
    group_card = await _card(chat)
    group_cost = group_card["account_group_review"]["cost"]

    assert group_cost == single_card["account_group_review"]["cost"] | {
        "runs_to_start": 3,
        "estimate_from_one_run": 126,
    }
    assert await _decide(chat, group_card, {"approved": True, "credential_ids": ["cred_2"]}) == 200
    result = await asyncio.wait_for(group, 5)
    assert isinstance(result, AccountGroupSubmission) and result.cost is not None
    assert (result.cost.runs_to_start, result.cost.estimate_from_one_run) == (1, 42)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["untested_draft", "saved_version_never_completed_since_its_last_write"])
async def test_a_card_with_no_qualifying_run_shows_no_run_blocks_or_estimate(
    chat: Chat, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    _metered(monkeypatch)
    await _seed_run(chat.env, group=False, credits=(30, 12))
    if case == "untested_draft":
        await _stage_draft(chat, tested=False, tested_run_id=None)
        chat.ctx.proposal_owner_turn_id, chat.ctx.proposal_revision = "turn_draft", 1
    else:
        async with chat.env.database.Session() as session:
            await session.execute(
                update(WorkflowRunModel)
                .where(WorkflowRunModel.workflow_permanent_id == RUN_GROUP_WPID)
                .values(created_at=datetime(2000, 1, 1))
            )
            await session.commit()

    task = _start_single_run(chat, {"login": "cred_1"})
    card = await _card(chat)

    assert card["account_group_review"]["cost"] == {
        "runs_to_start": 1,
        "balance_credits": 500,
        "stop_rule": STOP_RULE,
    }
    assert "based_on_inputs" not in card["account_group_review"]
    assert await _decide(chat, card, {"approved": False}) == 200
    await asyncio.wait_for(task, 5)


@pytest.mark.asyncio
async def test_a_ember_test_run_of_the_saved_version_is_cited_as_its_based_on_run(
    chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    _metered(monkeypatch)
    run_id = await _seed_run(chat.env, group=False, credits=(30, 12))
    async with chat.env.database.Session() as session:
        await session.execute(
            update(WorkflowRunModel)
            .where(WorkflowRunModel.workflow_run_id == run_id)
            .values(ember_session_id=chat.ctx.workflow_copilot_chat_id)
        )
        await session.commit()

    task = _start_single_run(chat, {"login": "cred_1"})
    card = await _card(chat)

    cost = card["account_group_review"]["cost"]
    assert cost["based_on_run_id"] == run_id
    assert cost["blocks_completed"] == cost["blocks_total"]
    assert cost["estimate_from_one_run"] == 42
    assert await _decide(chat, card, {"approved": False}) == 200
    await asyncio.wait_for(task, 5)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["tested", "edited_after_accept", "untested", "newer_real_run", "receipt_unreadable"])
async def test_after_accept_the_saved_version_cards_cite_the_run_that_tested_the_accepted_draft(
    chat: Chat, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    _metered(monkeypatch)
    tested_id = await _seed_run(chat.env, group=False, credits=(7, 0))
    await _stage_draft(chat, tested=case != "untested", tested_run_id=tested_id)
    await _accept(chat)
    saved = await chat.env.database.workflows.get_workflow_by_permanent_id(RUN_GROUP_WPID, RUN_GROUP_ORG)
    assert saved is not None and saved.version == 2
    receipt = (await _chat_row(chat)).accepted_tested_run
    assert receipt is not None
    assert (receipt.workflow_id, receipt.modified_at) == (saved.workflow_id, saved.modified_at)
    assert receipt.workflow_run_id == (None if case == "untested" else tested_id)
    expected: str | None = tested_id if case == "tested" else None
    if case == "edited_after_accept":
        await _edit_in_place(chat, version=2)
    elif case in ("newer_real_run", "receipt_unreadable"):
        expected = await _seed_run(chat.env, workflow_id=saved.workflow_id, group=False, credits=(30, 12))
    if case == "receipt_unreadable":
        get_run = chat.env.database.workflow_runs.get_workflow_run

        async def unreadable_receipt_run(workflow_run_id: str, *args: Any, **kwargs: Any) -> WorkflowRun | None:
            if workflow_run_id == tested_id:
                raise RuntimeError("down")
            return await get_run(workflow_run_id, *args, **kwargs)

        monkeypatch.setattr(chat.env.database.workflow_runs, "get_workflow_run", unreadable_receipt_run)

    single = _start_single_run(chat, {"login": "cred_1"})
    single_card = await _card(chat)
    assert await _decide(chat, single_card, {"approved": False}) == 200
    await asyncio.wait_for(single, 5)
    group = _start(chat, ["cred_1", "cred_2"])
    group_card = await _card(chat)
    assert await _decide(chat, group_card, {"approved": False}) == 200
    await asyncio.wait_for(group, 5)

    for card in (single_card, group_card):
        assert card["account_group_review"]["cost"].get("based_on_run_id") == expected


@pytest.mark.asyncio
async def test_an_older_accept_does_not_replace_the_tested_run_receipt_of_a_newer_one(chat: Chat) -> None:
    repo = chat.env.database.workflow_params
    chat_id = chat.ctx.workflow_copilot_chat_id
    assert chat_id is not None
    newer = datetime(2026, 1, 2)

    async def accept(modified_at: datetime, run_id: str | None) -> None:
        await repo.record_ember_draft_acceptance(
            RUN_GROUP_ORG,
            chat_id,
            owner_turn_id="turn_draft",
            revision=1,
            workflow_id="wf_1",
            version=1,
            modified_at=modified_at,
            tested_workflow_run_id=run_id,
        )

    await accept(newer, "wr_newer")
    await accept(datetime(2026, 1, 1), "wr_older")
    receipt = (await _chat_row(chat)).accepted_tested_run
    assert receipt is not None and (receipt.modified_at, receipt.workflow_run_id) == (newer, "wr_newer")

    await accept(newer, None)
    receipt = (await _chat_row(chat)).accepted_tested_run
    assert receipt is not None and (receipt.modified_at, receipt.workflow_run_id) == (newer, None)


def _limit_groups(monkeypatch: pytest.MonkeyPatch, max_items: int, max_concurrency: int) -> None:
    monkeypatch.setattr(
        app.AGENT_FUNCTION,
        "workflow_run_group_limits",
        AsyncMock(return_value=RunGroupLimits(max_items, max_concurrency)),
    )


def _start_rows(
    chat: Chat, rows: list[dict[str, JsonValue]], at_once: int = 3
) -> asyncio.Task[AccountGroupSubmission | AccountGroupRefusal]:
    with as_requester(request_principal.get_request_principal() or ORG_KEY):
        return asyncio.create_task(
            run_for_inputs(
                chat.ctx, tool_call_id=uuid4().hex, rows=rows, at_once=at_once, action_summary="Look up the note"
            )
        )


async def _approve_every_row(
    chat: Chat, task: asyncio.Task[AccountGroupSubmission | AccountGroupRefusal]
) -> AccountGroupSubmission:
    card = await _card(chat)
    keys = [row["credential_id"] for row in card["account_group_review"]["rows"]]
    assert await _decide(chat, card, {"approved": True, "item_keys": keys}) == 200
    result = await asyncio.wait_for(task, 5)
    assert isinstance(result, AccountGroupSubmission) and result.workflow_run_group_id is not None
    return result


async def _complete_first(chat: Chat, group_id: str, count: int) -> None:
    completed: set[str] = set()
    while len(completed) < count:
        await group_service.advance_workflow_run_group(group_id)
        for item in await chat.env.database.workflow_run_groups.get_items(group_id):
            if item.state == WorkflowRunGroupItemState.dispatched and len(completed) < count:
                await chat.env.database.workflow_runs.update_workflow_run(
                    item.workflow_run_id, status=WorkflowRunStatus.completed
                )
                completed.add(item.item_key)
    await group_service.advance_workflow_run_group(group_id)
    while not chat.frames.empty():
        chat.frames.get_nowait()


@pytest.mark.asyncio
async def test_input_rows_run_once_each_under_one_card_and_rerun_rows_start_unchecked(
    chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    _limit_groups(monkeypatch, max_items=100, max_concurrency=2)
    _metered(monkeypatch)
    rows: list[dict[str, JsonValue]] = [{"note": "alpha"}, {"note": "beta"}, {"note": "gamma"}]

    task = _start_rows(chat, rows, at_once=5)
    card = await _card(chat)
    review = card["account_group_review"]
    assert (review["row_group"], review["max_concurrency"]) == (True, 2)
    assert [row["label"] for row in review["rows"]] == ["note: alpha", "note: beta", "note: gamma"]
    assert [row["inputs"] for row in review["rows"]] == rows
    assert review["cost"]["runs_to_start"] == 3
    keys = [row["credential_id"] for row in review["rows"]]
    assert await _decide(chat, card, {"approved": True, "credential_ids": keys}) == 409
    assert await _decide(chat, card, {"approved": True, "item_keys": keys}) == 200
    result = await asyncio.wait_for(task, 5)

    assert isinstance(result, AccountGroupSubmission) and result.dispatched
    assert result.note.startswith("Up to 2 runs execute at a time.")
    group_id = result.workflow_run_group_id
    assert group_id is not None
    items = await chat.env.database.workflow_run_groups.get_items(group_id)
    assert [item.parameters for item in items] == rows
    async with chat.env.database.Session() as session:
        stored = await session.get(WorkflowRunGroupModel, group_id)
        assert stored is not None and stored.max_concurrency == 2

    await _complete_first(chat, group_id, 1)
    status = await account_group_status(chat.ctx, group_id)
    assert isinstance(status, AccountGroupState) and status.next_offset is None
    assert [(row.label, row.outcome) for row in status.rows] == [
        ("note: alpha", WorkflowRunGroupItemOutcome.completed),
        ("note: beta", WorkflowRunGroupItemOutcome.in_progress),
        ("note: gamma", WorkflowRunGroupItemOutcome.in_progress),
    ]

    later = _start_rows(chat, [{"note": "gamma"}, {"note": "delta"}, {"note": "alpha"}, {"note": "beta"}])
    later_card = await _card(chat)
    assert [(row["label"], row["preselected"]) for row in later_card["account_group_review"]["rows"]] == [
        ("note: gamma", False),
        ("note: delta", True),
        ("note: alpha", False),
        ("note: beta", False),
    ]
    assert await _decide(chat, later_card, {"approved": False}) == 200
    await asyncio.wait_for(later, 5)

    cancel = asyncio.create_task(
        cancel_account_group(chat.ctx, tool_call_id="call-cancel", workflow_run_group_id=group_id)
    )
    cancel_card = await _card(chat)
    unfinished = cancel_card["account_group_cancel"]
    assert unfinished["unfinished_count"] == 2
    assert [row["label"] for row in unfinished["unfinished_rows"]] == ["note: beta", "note: gamma"]
    assert await _decide(chat, cancel_card, {"approved": True, "credential_ids": []}) == 200
    canceled = await asyncio.wait_for(cancel, 5)
    assert isinstance(canceled, AccountGroupState) and canceled.cancel_approved is True
    assert canceled.counts == {WorkflowRunGroupItemOutcome.completed: 1, WorkflowRunGroupItemOutcome.canceled: 2}


async def _keep_browser_session(chat: Chat) -> None:
    async with chat.env.database.Session() as session:
        await session.execute(
            update(WorkflowModel).where(WorkflowModel.workflow_id == "wf_1").values(persist_browser_session=True)
        )
        await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "rows", "way_through"),
    [
        ("credential_input", [{"note": "a"}, {"login": "cred_1"}], "run_workflow_for_accounts"),
        ("key_order_duplicate", [{"note": "a", "city": "b"}, {"city": "b", "note": "a"}], "Pass each row once"),
        ("saved_default_duplicate", [{"note": "a"}, {"note": "a", "city": "none"}], "Pass each row once"),
        ("null_duplicate", [{"note": "a", "city": None}, {"note": "a"}], "Pass each row once"),
        ("object_as_text_duplicate", [{"city": {"x": 1}}, {"city": '{"x": 1}'}], "Pass each row once"),
        ("flag_off", [{"note": "a"}], "run_saved_workflow"),
        ("over_limit", [{"note": "a"}, {"note": "b"}, {"note": "c"}], "Split the rows"),
        ("unknown_input", [{"town": "a"}], "input keys"),
        ("not_fresh_browser", [{"note": "a"}], "persist_browser_session"),
        ("secret_value", [{"note": SECRET}], "saved credential"),
        ("no_rows", [], "at least one row"),
    ],
)
async def test_a_refused_input_group_shows_no_card_and_names_a_way_through(
    chat: Chat, monkeypatch: pytest.MonkeyPatch, case: str, rows: list[dict[str, JsonValue]], way_through: str
) -> None:
    await chat.env.database.workflow_params.create_workflow_parameter(
        workflow_id="wf_1", workflow_parameter_type=WorkflowParameterType.STRING, key="city", default_value="none"
    )
    if case == "flag_off":
        monkeypatch.setattr(settings, "WORKFLOW_RUN_GROUPS_SUBMIT_ENABLED", False)
    if case == "over_limit":
        _limit_groups(monkeypatch, max_items=2, max_concurrency=1)
    if case == "not_fresh_browser":
        await _keep_browser_session(chat)
    if case == "secret_value":
        register_secret_scrub_value(chat.ctx, SECRET)

    result = await asyncio.wait_for(_start_rows(chat, rows), 5)

    assert isinstance(result, AccountGroupRefusal) and result.dispatched is False
    assert way_through in result.error and SECRET not in result.error
    assert chat.frames.empty()
    assert await _groups_from_this_chat(chat) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("approval", ["submit", "resume"])
async def test_an_input_that_takes_a_login_after_the_review_refuses_the_approval(chat: Chat, approval: str) -> None:
    group_id = None
    if approval == "resume":
        submitted = await _approve_every_row(chat, _start_rows(chat, [{"note": "alpha"}, {"note": "beta"}], at_once=1))
        group_id = submitted.workflow_run_group_id
        assert group_id is not None
        with as_requester(ORG_KEY):
            assert isinstance(await hold_account_group(chat.ctx, group_id), AccountGroupState)
        async with chat.env.database.Session() as session:
            session.add(
                WorkflowModel(
                    workflow_id="wf_2",
                    workflow_permanent_id=RUN_GROUP_WPID,
                    organization_id=RUN_GROUP_ORG,
                    title="Workflow",
                    version=2,
                    workflow_definition=run_group_definition(run_group_task_block()),
                )
            )
            await session.commit()
        for key in ("login", "note"):
            await chat.env.database.workflow_params.create_workflow_parameter(
                workflow_id="wf_2",
                workflow_parameter_type=WorkflowParameterType.CREDENTIAL_ID,
                key=key,
                default_value=None,
            )
        with as_requester(ORG_KEY):
            task = asyncio.create_task(
                resume_account_group(chat.ctx, tool_call_id="call-resume", workflow_run_group_id=group_id)
            )
        card = await _card(chat)
        assert card["account_group_resume"]["version"] == 2
        decision: dict[str, Any] = {"approved": True, "credential_ids": []}
    else:
        task = _start_rows(chat, [{"note": "alpha"}])
        card = await _card(chat)
        async with chat.env.database.Session() as session:
            await session.execute(
                update(WorkflowParameterModel)
                .where(WorkflowParameterModel.key == "note")
                .values(workflow_parameter_type=WorkflowParameterType.CREDENTIAL_ID.value)
            )
            await session.commit()
        decision = {
            "approved": True,
            "item_keys": [row["credential_id"] for row in card["account_group_review"]["rows"]],
        }

    with as_requester(ORG_KEY):
        assert await _decide(chat, card, decision) == 200
    result = await asyncio.wait_for(task, 5)

    assert isinstance(result, AccountGroupRefusal) and "run_workflow_for_accounts" in result.error
    if group_id is None:
        assert await _groups_from_this_chat(chat) == 0
    else:
        group = await group_service.get_workflow_run_group(group_id, RUN_GROUP_ORG)
        assert group.status == WorkflowRunGroupStatus.paused and group.workflow_id == "wf_1"
        items = await chat.env.database.workflow_run_groups.get_items(group_id)
        assert (items[1].state, items[1].parameters) == (WorkflowRunGroupItemState.pending, {"note": "beta"})


@pytest.mark.asyncio
async def test_a_large_input_group_pages_in_submission_order_and_its_results_stay_bounded(
    chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    _limit_groups(monkeypatch, max_items=100, max_concurrency=4)
    rows: list[dict[str, JsonValue]] = [{"note": f"n{i}"} for i in range(60)]
    submitted = await _approve_every_row(chat, _start_rows(chat, rows, at_once=4))
    group_id = submitted.workflow_run_group_id
    assert group_id is not None
    assert (len(submitted.rows), submitted.next_offset, submitted.repeated_count) == (25, 25, 0)
    assert "n59" not in submitted.model_dump_json() and '"inputs"' not in submitted.model_dump_json()
    history = await chat.client.get("/history", params={"workflow_copilot_chat_id": chat.ctx.workflow_copilot_chat_id})
    recorded = QuestionInteraction.model_validate(history.json()["question_interactions"][0]).tool_result()
    assert recorded["approved_count"] == 60 and "approved_credential_ids" not in recorded
    assert "n0" not in to_json(recorded).decode()

    await _complete_first(chat, group_id, 28)
    first = await account_group_status(chat.ctx, group_id)
    second = await account_group_status(chat.ctx, group_id, offset=25)
    third = await account_group_status(chat.ctx, group_id, offset=50)
    assert isinstance(first, AccountGroupState) and isinstance(second, AccountGroupState)
    assert isinstance(third, AccountGroupState)
    assert {row.outcome for row in first.rows} == {WorkflowRunGroupItemOutcome.completed}
    assert [row.label for row in first.rows + second.rows + third.rows] == [f"note: n{i}" for i in range(60)]
    assert (first.next_offset, second.next_offset, third.next_offset) == (25, 50, None)
    assert first.counts is not None and first.counts[WorkflowRunGroupItemOutcome.completed] == 28
    assert sum(first.counts.values()) == 60

    read = _spy_run_reads(monkeypatch)
    pages: list[RunGroupResults] = []
    cursor = None
    with as_requester(ORG_KEY):
        while True:
            page = await run_group_results(chat.ctx, group_id, cursor=cursor)
            assert isinstance(page, RunGroupResults) and page.rows is not None
            pages.append(page)
            if page.next_cursor is None:
                break
            cursor = page.next_cursor
    indexed = [row for page in pages for row in page.rows or []]
    assert [len(page.rows or []) for page in pages] == [25, 25, 10] and pages[0].counts == first.counts
    assert [row.inputs for row in indexed[:28]] == [{"note": f"n{i}"} for i in range(28)]
    assert all(row.inputs in ({}, {"note": f"n{row.position}"}) for row in indexed)
    assert all(row.output is None and row.output_state is None for row in indexed) and read == []
    assert pages[0].page_url == f"{settings.SKYVERN_APP_URL.rstrip('/')}/run-groups/{group_id}"

    cancel = asyncio.create_task(
        cancel_account_group(chat.ctx, tool_call_id="call-cancel", workflow_run_group_id=group_id)
    )
    cancel_card = await _card(chat)
    unfinished = cancel_card["account_group_cancel"]
    assert (unfinished["unfinished_count"], len(unfinished["unfinished_rows"])) == (32, 25)
    assert unfinished["unfinished_rows"][0]["label"] == "note: n28"
    assert await _decide(chat, cancel_card, {"approved": True, "credential_ids": []}) == 200
    canceled = await asyncio.wait_for(cancel, 5)
    assert isinstance(canceled, AccountGroupState) and canceled.cancel_approved is True and len(canceled.rows) == 25


@pytest.mark.asyncio
async def test_history_links_an_input_group_whose_record_failed_by_rebuilding_its_request(
    chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    _limit_groups(monkeypatch, max_items=100, max_concurrency=2)
    monkeypatch.setattr(
        chat.env.database.workflow_params,
        "record_ember_account_group_submission",
        AsyncMock(side_effect=RuntimeError("record failed")),
    )
    submitted = await _approve_every_row(chat, _start_rows(chat, [{"note": "a"}, {"note": "b"}], at_once=2))

    history = await chat.client.get("/history", params={"workflow_copilot_chat_id": chat.ctx.workflow_copilot_chat_id})
    (restored,) = history.json()["question_interactions"]
    assert restored["account_group_review"]["workflow_run_group_id"] == submitted.workflow_run_group_id


@pytest.mark.parametrize(
    ("tool_name", "flag", "enabled", "card_support", "offered"),
    [
        ("run_saved_workflow", "EMBER_ACCOUNT_GROUP_SUBMIT_ENABLED", True, {"supports_single_run_card": True}, True),
        ("run_saved_workflow", "EMBER_ACCOUNT_GROUP_SUBMIT_ENABLED", True, {"supports_single_run_card": False}, False),
        ("run_saved_workflow", "EMBER_ACCOUNT_GROUP_SUBMIT_ENABLED", False, {"supports_single_run_card": True}, False),
        (
            "run_workflow_for_inputs",
            "WORKFLOW_RUN_GROUPS_SUBMIT_ENABLED",
            True,
            {"supports_input_group_card": True, "supports_account_group_card": True},
            True,
        ),
        (
            "run_workflow_for_inputs",
            "WORKFLOW_RUN_GROUPS_SUBMIT_ENABLED",
            True,
            {"supports_input_group_card": False, "supports_account_group_card": True},
            False,
        ),
        (
            "run_workflow_for_inputs",
            "WORKFLOW_RUN_GROUPS_SUBMIT_ENABLED",
            True,
            {"supports_input_group_card": True, "supports_account_group_card": False},
            False,
        ),
        (
            "run_workflow_for_inputs",
            "WORKFLOW_RUN_GROUPS_SUBMIT_ENABLED",
            False,
            {"supports_input_group_card": True, "supports_account_group_card": True},
            False,
        ),
        ("ask_user", "EMBER_RUN_GROUP_CHECK_BACKS_ENABLED", True, {"unattended": True}, False),
        (
            "cancel_account_group",
            "EMBER_RUN_GROUP_CHECK_BACKS_ENABLED",
            True,
            {"supports_account_group_card": True, "unattended": True},
            False,
        ),
        (
            "hold_account_group",
            "EMBER_RUN_GROUP_CHECK_BACKS_ENABLED",
            True,
            {"supports_account_group_card": True, "unattended": True},
            True,
        ),
        (
            "check_back_on_run_group",
            "EMBER_RUN_GROUP_CHECK_BACKS_ENABLED",
            True,
            {"supports_account_group_card": True, "unattended": True},
            True,
        ),
        (
            "check_back_on_run_group",
            "EMBER_RUN_GROUP_CHECK_BACKS_ENABLED",
            False,
            {"supports_account_group_card": True},
            False,
        ),
        (
            "hold_account_group",
            "EMBER_RUN_GROUP_CHECK_BACKS_ENABLED",
            False,
            {"supports_account_group_card": True},
            False,
        ),
    ],
)
def test_a_run_tool_is_offered_only_to_clients_that_render_its_card(
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    flag: str,
    enabled: bool,
    card_support: dict[str, bool],
    offered: bool,
) -> None:
    monkeypatch.setattr(settings, flag, enabled)
    names = {
        tool.name
        for tool in ember_native_tools(
            supports_question_tool=True, browser_code_available=False, run_tools_available=True, **card_support
        )
    }

    assert (tool_name in names) is offered


@pytest.mark.asyncio
@pytest.mark.parametrize("lookup", ["read_error", "chat_on_another_workflow"])
async def test_input_group_status_labels_rows_by_position_when_its_review_cannot_be_tied_to_the_workflow(
    chat: Chat, monkeypatch: pytest.MonkeyPatch, lookup: str
) -> None:
    submitted = await _approve_every_row(chat, _start_rows(chat, [{"note": "a"}, {"note": "b"}, {"note": "c"}]))
    group_id = submitted.workflow_run_group_id
    assert group_id is not None
    await _complete_first(chat, group_id, 1)
    repository = chat.env.database.workflow_params
    read_chat = repository.get_ember_chat_by_id

    async def other_workflows_chat(*args: Any, **kwargs: Any) -> EmberChat:
        found = await read_chat(*args, **kwargs)
        assert found is not None
        return found.model_copy(update={"workflow_permanent_id": "wpid_other"})

    monkeypatch.setattr(
        repository,
        "get_ember_chat_by_id",
        AsyncMock(side_effect=RuntimeError("read failed")) if lookup == "read_error" else other_workflows_chat,
    )
    status = await account_group_status(chat.ctx, group_id)

    assert isinstance(status, AccountGroupState)
    assert [row.label for row in status.rows] == ["Row 1", "Row 2", "Row 3"]
    assert status.rows[0].outcome == WorkflowRunGroupItemOutcome.completed and status.rows[0].workflow_run_id
    assert status.counts is not None and status.counts[WorkflowRunGroupItemOutcome.completed] == 1
    assert sum(status.counts.values()) == 3


@pytest.mark.asyncio
async def test_login_group_status_keeps_logins_hidden_from_this_user_out_of_its_rows(
    chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    group_id = await _running_group_of_three(chat)
    monkeypatch.setattr(account_groups, "load_credentials", AsyncMock(return_value=[]))

    status = await account_group_status(chat.ctx, group_id)
    with as_requester(ORG_KEY):
        results = await run_group_results(chat.ctx, group_id)
        refused = await run_group_results(chat.ctx, group_id, row_keys=["cred_1"])

    assert isinstance(status, AccountGroupState)
    assert status.rows == []
    assert status.counts is not None and sum(status.counts.values()) == 3
    assert isinstance(results, RunGroupResults) and results.rows == [] and sum(results.counts.values()) == 3
    assert isinstance(refused, AccountGroupRefusal)


async def _results_label_login_rows_with_the_masked_account(chat: Chat, monkeypatch: pytest.MonkeyPatch) -> None:
    group_id = await _running_group_of_three(chat)

    status = await account_group_status(chat.ctx, group_id)
    with as_requester(ORG_KEY):
        results = await run_group_results(chat.ctx, group_id)
        named = await run_group_results(chat.ctx, group_id, row_keys=["cred_2"])

    assert isinstance(status, AccountGroupState)
    assert isinstance(results, RunGroupResults) and results.rows is not None
    assert [(row.row_key, row.label) for row in results.rows] == [(row.credential_id, row.label) for row in status.rows]
    assert all(row.label for row in results.rows)
    assert isinstance(named, RunGroupResults) and named.row_results is not None
    assert named.row_results[0].label == results.rows[1].label


async def _a_completed_row_proposed_again_with_its_number_as_text_starts_unchecked(chat: Chat) -> None:
    await chat.env.database.workflow_params.create_workflow_parameter(
        workflow_id="wf_1", workflow_parameter_type=WorkflowParameterType.INTEGER, key="count", default_value=None
    )
    submitted = await _approve_every_row(chat, _start_rows(chat, [{"count": 5}]))
    assert submitted.workflow_run_group_id is not None
    await _complete_first(chat, submitted.workflow_run_group_id, 1)

    later = _start_rows(chat, [{"count": "5"}])
    card = await _card(chat)
    assert [row["preselected"] for row in card["account_group_review"]["rows"]] == [False]
    assert await _decide(chat, card, {"approved": False}) == 200
    await asyncio.wait_for(later, 5)


async def _a_json_null_input_is_a_different_row_from_one_that_leaves_it_to_its_default(chat: Chat) -> None:
    await chat.env.database.workflow_params.create_workflow_parameter(
        workflow_id="wf_1", workflow_parameter_type=WorkflowParameterType.JSON, key="options", default_value={"x": 1}
    )
    proposed = _start_rows(chat, [{"note": "a"}, {"note": "a", "options": "null"}])
    card = await _card(chat)
    assert len(card["account_group_review"]["rows"]) == 2
    assert await _decide(chat, card, {"approved": False}) == 200
    await asyncio.wait_for(proposed, 5)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["number_as_text", "json_null"])
async def test_an_input_row_is_matched_by_its_typed_value(chat: Chat, case: str) -> None:
    if case == "number_as_text":
        await _a_completed_row_proposed_again_with_its_number_as_text_starts_unchecked(chat)
    else:
        await _a_json_null_input_is_a_different_row_from_one_that_leaves_it_to_its_default(chat)


@pytest.mark.asyncio
async def test_an_input_group_cancel_card_lists_unfinished_runs_by_position_without_its_review(
    chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    submitted = await _approve_every_row(chat, _start_rows(chat, [{"note": "a"}, {"note": "b"}, {"note": "c"}]))
    group_id = submitted.workflow_run_group_id
    assert group_id is not None
    await _complete_first(chat, group_id, 1)
    monkeypatch.setattr(account_groups, "_row_group_review", AsyncMock(return_value=None))

    cancel = asyncio.create_task(
        cancel_account_group(chat.ctx, tool_call_id="call-cancel", workflow_run_group_id=group_id)
    )
    card = await _card(chat)
    unfinished = card["account_group_cancel"]
    assert unfinished["unfinished_count"] == 2
    assert [row["label"] for row in unfinished["unfinished_rows"]] == ["Row 2", "Row 3"]
    assert await _decide(chat, card, {"approved": False}) == 200
    kept = await asyncio.wait_for(cancel, 5)
    assert isinstance(kept, AccountGroupState) and kept.cancel_approved is False
    assert kept.counts is not None and sum(kept.counts.values()) == 3


async def _input_group(chat: Chat, notes: list[str], finished: int) -> tuple[str, list[str], list[str]]:
    submitted = await _approve_every_row(chat, _start_rows(chat, [{"note": note} for note in notes], at_once=3))
    group_id = submitted.workflow_run_group_id
    assert group_id is not None
    await _complete_first(chat, group_id, finished)
    items = await chat.env.database.workflow_run_groups.get_items(group_id)
    return group_id, [item.item_key for item in items], [item.workflow_run_id for item in items]


async def _record_outputs(chat: Chat, output_parameter_id: str, outputs: dict[str, JsonValue]) -> None:
    async with chat.env.database.Session() as session:
        session.add_all(
            WorkflowRunOutputParameterModel(
                workflow_run_id=run_id, output_parameter_id=output_parameter_id, value=value
            )
            for run_id, value in outputs.items()
        )
        await session.commit()


async def _save_newer_version_ending_in_summary(chat: Chat) -> None:
    async with chat.env.database.Session() as session:
        session.add_all(
            [
                OutputParameterModel(output_parameter_id="login_id", workflow_id="wf_1", key="login"),
                OutputParameterModel(output_parameter_id="summary_id", workflow_id="wf_2", key="summary"),
                WorkflowModel(
                    workflow_id="wf_2",
                    workflow_permanent_id=RUN_GROUP_WPID,
                    organization_id=RUN_GROUP_ORG,
                    title="Workflow",
                    version=2,
                    workflow_definition=run_group_definition(
                        TaskBlock(
                            label="summary",
                            url="https://example.com",
                            output_parameter=make_block_output_parameter("summary", "wf_2"),
                        )
                    ),
                ),
            ]
        )
        await session.commit()


def _spy_run_reads(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    read: list[str] = []
    build = run_service.build_workflow_and_run_from_workflow_run_id

    async def spy(organization_id: str, workflow_run_id: str, cap_output_values: bool) -> Any:
        read.append(workflow_run_id)
        return await build(organization_id, workflow_run_id, cap_output_values)

    monkeypatch.setattr(run_service, "build_workflow_and_run_from_workflow_run_id", spy)
    return read


async def _set_executed_last_block(chat: Chat, block: BlockTypeVar) -> None:
    async with chat.env.database.Session() as session:
        await session.execute(
            update(WorkflowModel)
            .where(WorkflowModel.workflow_id == "wf_1")
            .values(workflow_definition=run_group_definition(block))
        )
        await session.commit()


async def _results_index_pages_stay_in_budget(chat: Chat, monkeypatch: pytest.MonkeyPatch) -> None:
    group_id, keys, _ = await _input_group(chat, ["alpha-note", "b" * 900, "gamma-note", "delta-note"], finished=4)
    monkeypatch.setattr(account_groups, "_RUN_RESULTS_PAGE_CHAR_BUDGET", 600)

    pages: list[RunGroupResults] = []
    cursor = None
    with as_requester(ORG_KEY):
        while True:
            page = await run_group_results(chat.ctx, group_id, cursor=cursor)
            assert isinstance(page, RunGroupResults) and page.rows is not None
            pages.append(page)
            if page.next_cursor is None:
                break
            cursor = page.next_cursor

    assert len(pages) > 1
    assert all(len(page.model_dump_json(exclude_none=True)) <= 600 for page in pages)
    rows = [row for page in pages for row in page.rows or []]
    assert [row.row_key for row in rows] == keys
    assert (rows[1].inputs, rows[1].inputs_too_large) == (None, True)
    assert rows[0].inputs == {"note": "alpha-note"}


async def _results_refused(chat: Chat, monkeypatch: pytest.MonkeyPatch, case: str) -> None:
    group_id, keys, run_ids = await _input_group(chat, ["alpha-note", "beta-note"], finished=2)
    _, other_keys, _ = await _input_group(chat, ["other-note"], finished=1)
    await _save_newer_version_ending_in_summary(chat)
    await _record_outputs(chat, "login_id", {run_id: "found alpha" for run_id in run_ids})
    row_keys: list[str] | None = None
    cursor = None
    if case == "foreign_workflow":
        chat.ctx.workflow_permanent_id = "wpid_other"
    elif case == "foreign_org":
        chat.ctx.organization_id = "o_other"
    elif case in ("run_read_denied", "workflow_read_denied"):
        denied_action = "workflow.read" if case == "workflow_read_denied" else "workflow_run.read"

        async def deny_read(_: RequestPrincipal, action: str | None, __: BearerIdentityStatus | None) -> None:
            if action == denied_action:
                raise HTTPException(status_code=403, detail="Forbidden")

        monkeypatch.setattr(app.AGENT_FUNCTION, "enforce_request_role", deny_read)
    elif case == "folder_denied":
        monkeypatch.setattr(
            app.AGENT_FUNCTION, "enforce_folder_access_for_runs", AsyncMock(side_effect=HTTPException(status_code=403))
        )
    elif case.endswith("_for_named_rows"):
        denied = "enforce_folder_access" if case.startswith("group") else "enforce_folder_access_for_runs"
        monkeypatch.setattr(app.AGENT_FUNCTION, denied, AsyncMock(side_effect=HTTPException(status_code=403)))
        row_keys = [keys[0]]
    elif case == "foreign_row_key":
        row_keys = [keys[0], "f" * 64]
    elif case == "other_groups_row_key":
        row_keys = [keys[0], other_keys[0]]
    elif case == "foreign_cursor":
        cursor = "wrg_other:0"
    elif case == "too_many_row_keys":
        monkeypatch.setattr(account_groups, "RUN_RESULTS_MAX_ROW_KEYS", 1)
        row_keys = keys
    else:
        cursor, row_keys = f"{group_id}:0", [keys[0]]

    with as_requester(ORG_KEY):
        refused = await run_group_results(chat.ctx, group_id, cursor=cursor, row_keys=row_keys)

    assert isinstance(refused, AccountGroupRefusal)
    dumped = refused.model_dump_json()
    assert "alpha" not in dumped and run_ids[0] not in dumped


async def _results_named_rows(chat: Chat, monkeypatch: pytest.MonkeyPatch) -> None:
    secret_note = "secret-note-7781"
    notes = [
        "alpha-note",
        secret_note,
        "zero-note",
        "silent-note",
        "removed",
        "redacted",
        "capped",
        "null",
        "large",
        "waiting-note",
        "queued-note",
    ]
    group_id, keys, run_ids = await _input_group(chat, notes, finished=9)
    register_secret_scrub_value(chat.ctx, secret_note)
    register_secret_scrub_value(chat.ctx, "secret-name-6613")
    await _save_newer_version_ending_in_summary(chat)
    await _record_outputs(
        chat,
        "login_id",
        {
            run_ids[0]: {"people": [{"name": "Ada"}], "offices": []},
            run_ids[1]: f"saw {secret_note}",
            run_ids[2]: [],
            run_ids[4]: SCRUBBED_VALUE,
            run_ids[5]: REDACTED_SECRET_PLACEHOLDER,
            run_ids[6]: {"people": [{"name": f"secret-name-6613 {'n' * 400}"} for _ in range(5)]},
            run_ids[7]: None,
            run_ids[8]: "x" * 2_000,
        },
    )
    await _record_outputs(chat, "summary_id", {run_ids[3]: "newer version output"})
    alpha, secret, zero, silent, removed, redacted, capped, null, large, waiting, queued = keys
    read = _spy_run_reads(monkeypatch)

    with as_requester(ORG_KEY):
        named = await run_group_results(
            chat.ctx, group_id, row_keys=[alpha, zero, alpha, silent, waiting, queued, secret]
        )
        with monkeypatch.context() as capped_values:
            capped_values.setattr(response_value_caps, "RUN_RESPONSE_MAX_VALUE_BYTES", 1_000)
            masked = await run_group_results(chat.ctx, group_id, row_keys=[removed, redacted, capped, null])

    assert isinstance(named, RunGroupResults) and named.rows is None and named.row_results is not None
    assert [row.row_key for row in named.row_results] == [alpha, zero, silent, waiting, queued, secret]
    assert named.deferred_row_keys == []
    states = {row.row_key: (row.output_state, row.output) for row in named.row_results}
    alpha_inputs = named.row_results[0].inputs
    assert alpha_inputs is not None and alpha_inputs["note"] == "alpha-note"
    assert states[alpha] == ("recorded", {"login": {"people": [{"name": "Ada"}], "offices": []}})
    assert states[zero] == ("recorded", {"login": []})
    assert states[silent] == ("unavailable", None)
    assert states[waiting] == ("pending", None)
    assert states[queued] == ("pending", None)
    assert states[secret][0] == "recorded"
    assert isinstance(masked, RunGroupResults) and masked.row_results is not None
    states = {row.row_key: (row.output_state, row.output) for row in masked.row_results}
    assert states[removed] == ("unavailable", None)
    assert states[redacted] == ("redacted", {"login": REDACTED_SECRET_PLACEHOLDER})
    assert states[capped][0] == "truncated" and "n" * 400 in json.dumps(states[capped][1])
    assert states[null] == ("recorded", {"login": None})
    dumped = named.model_dump_json() + masked.model_dump_json()
    assert secret_note not in dumped and "newer version output" not in dumped and "secret-name-6613" not in dumped

    read.clear()
    monkeypatch.setattr(account_groups, "_RUN_RESULTS_DETAIL_CHAR_BUDGET", 1_200)
    with as_requester(ORG_KEY):
        stopped = await run_group_results(chat.ctx, group_id, row_keys=[alpha, large, zero])
    assert isinstance(stopped, RunGroupResults) and stopped.row_results is not None
    assert [row.row_key for row in stopped.row_results] == [alpha]
    assert stopped.deferred_row_keys == [large, zero] and run_ids[2] not in read
    assert len(stopped.model_dump_json(exclude_none=True)) <= 1_200

    monkeypatch.setattr(account_groups, "_RUN_RESULTS_DETAIL_CHAR_BUDGET", 1)
    with as_requester(ORG_KEY):
        bounded = await run_group_results(chat.ctx, group_id, row_keys=[large, zero, silent])
    assert isinstance(bounded, RunGroupResults) and bounded.row_results is not None
    [first] = bounded.row_results
    assert (first.row_key, first.workflow_run_id, first.output_state, first.output) == (
        large,
        run_ids[8],
        "too_large",
        None,
    )
    assert bounded.deferred_row_keys == [zero, silent] and bounded.page_path == f"/run-groups/{group_id}"


async def _results_unreadable_rows(chat: Chat, monkeypatch: pytest.MonkeyPatch) -> None:
    group_id, keys, run_ids = await _input_group(chat, ["alpha-note", "beta-note", "gamma-note"], finished=3)
    await _save_newer_version_ending_in_summary(chat)
    await _record_outputs(chat, "login_id", {run_id: "found" for run_id in run_ids})
    read_parameters = app.DATABASE.workflow_runs.get_workflow_run_parameters
    build = run_service.build_workflow_and_run_from_workflow_run_id

    async def fail_inputs(workflow_run_id: str) -> Any:
        if workflow_run_id == run_ids[1]:
            raise RuntimeError("read failed")
        return await read_parameters(workflow_run_id)

    async def fail_run(organization_id: str, workflow_run_id: str, cap_output_values: bool) -> Any:
        if workflow_run_id == run_ids[2]:
            raise RuntimeError("storage timeout")
        return await build(organization_id, workflow_run_id, cap_output_values)

    monkeypatch.setattr(app.DATABASE.workflow_runs, "get_workflow_run_parameters", fail_inputs)
    monkeypatch.setattr(run_service, "build_workflow_and_run_from_workflow_run_id", fail_run)
    with as_requester(ORG_KEY):
        page = await run_group_results(chat.ctx, group_id)
        named = await run_group_results(chat.ctx, group_id, row_keys=keys)

    assert isinstance(page, RunGroupResults) and page.rows is not None
    assert [(row.row_key, row.inputs, row.inputs_unavailable) for row in page.rows] == [
        (keys[0], {"note": "alpha-note"}, None),
        (keys[1], None, True),
        (keys[2], {"note": "gamma-note"}, None),
    ]
    assert isinstance(named, RunGroupResults) and named.row_results is not None
    assert [(row.row_key, row.output_state) for row in named.row_results] == [
        (keys[0], "recorded"),
        (keys[1], "unavailable"),
        (keys[2], "unavailable"),
    ]


async def _results_after_an_in_place_edit(chat: Chat, monkeypatch: pytest.MonkeyPatch) -> None:
    group_id, keys, run_ids = await _input_group(chat, ["alpha-note"], finished=1)
    await _record_outputs(chat, "login_id", {run_ids[0]: "found before the edit"})
    async with chat.env.database.Session() as session:
        session.add(OutputParameterModel(output_parameter_id="login_id", workflow_id="wf_1", key="login"))
        await session.execute(
            update(WorkflowParameterModel)
            .where(WorkflowParameterModel.key == "note")
            .values(deleted_at=datetime.now(UTC).replace(tzinfo=None))
        )
        await session.commit()
    await _set_executed_last_block(
        chat, CodeBlock(label="login", code="result = 1", output_parameter=make_block_output_parameter("login"))
    )

    with as_requester(ORG_KEY):
        page = await run_group_results(chat.ctx, group_id)
        named = await run_group_results(chat.ctx, group_id, row_keys=keys)

    assert isinstance(page, RunGroupResults) and page.rows is not None
    assert isinstance(named, RunGroupResults) and named.row_results is not None
    [row] = named.row_results
    assert (row.output_state, row.output_unavailable_reason, row.output) == ("unavailable", "definition_changed", None)
    assert page.rows[0].inputs == {} and row.inputs == {}
    dumped = page.model_dump_json() + named.model_dump_json()
    assert "alpha-note" not in dumped and "found before the edit" not in dumped


async def _results_after_a_credential_input_became_text(chat: Chat, monkeypatch: pytest.MonkeyPatch) -> None:
    group_id, keys, _ = await _input_group(chat, ["acct-ran-with-4471"], finished=1)
    async with chat.env.database.Session() as session:
        await session.execute(
            update(WorkflowParameterModel)
            .where(WorkflowParameterModel.key == "note")
            .values(workflow_parameter_type="credential_id", deleted_at=datetime.now(UTC).replace(tzinfo=None))
        )
        session.add(WorkflowParameterModel(workflow_id="wf_1", key="note", workflow_parameter_type="string"))
        await session.commit()

    with as_requester(ORG_KEY):
        page = await run_group_results(chat.ctx, group_id)
        named = await run_group_results(chat.ctx, group_id, row_keys=keys)

    assert isinstance(page, RunGroupResults) and page.rows is not None
    assert isinstance(named, RunGroupResults) and named.row_results is not None
    assert page.rows[0].inputs == {"note": REDACTED_SECRET_PLACEHOLDER}
    assert named.row_results[0].inputs == {"note": REDACTED_SECRET_PLACEHOLDER}
    assert "acct-ran-with-4471" not in page.model_dump_json() + named.model_dump_json()


_RESULTS_CASES = {
    "index_pages_stay_in_budget": _results_index_pages_stay_in_budget,
    "named_rows": _results_named_rows,
    "unreadable_rows": _results_unreadable_rows,
    "in_place_edit_after_the_runs": _results_after_an_in_place_edit,
    "credential_input_retyped_to_text": _results_after_a_credential_input_became_text,
    "login_rows_labeled_by_masked_account": _results_label_login_rows_with_the_masked_account,
}
_RESULTS_REFUSALS = (
    "foreign_workflow",
    "foreign_org",
    "run_read_denied",
    "workflow_read_denied",
    "folder_denied",
    "group_folder_denied_for_named_rows",
    "run_folder_denied_for_named_rows",
    "foreign_row_key",
    "other_groups_row_key",
    "foreign_cursor",
    "too_many_row_keys",
    "cursor_with_row_keys",
)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", [*_RESULTS_CASES, *_RESULTS_REFUSALS])
async def test_group_results_disclose_only_this_groups_rows_within_budget(
    chat: Chat, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    if case in _RESULTS_REFUSALS:
        await _results_refused(chat, monkeypatch, case)
    else:
        await _RESULTS_CASES[case](chat, monkeypatch)


USER = RequestPrincipal(RUN_GROUP_ORG, AuthKind.bearer, "user_1")


@dataclass
class CheckBack:
    group_id: str
    model_calls: list[EmberChatRequest]
    agent_failures: list[Exception]
    api_keys: list[str | None]


async def _org_key(chat: Chat, secret: str) -> RequestPrincipal:
    token = await chat.env.database.organizations.create_org_auth_token(
        RUN_GROUP_ORG, OrganizationAuthTokenType.api, secret
    )
    return RequestPrincipal(RUN_GROUP_ORG, AuthKind.api_key, api_key_token_id=token.id, api_key_access_mode="full_org")


async def _armed_check_back(
    chat: Chat, monkeypatch: pytest.MonkeyPatch, *, finish: int = 1, arming: RequestPrincipal = USER
) -> CheckBack:
    with as_requester(USER):
        submitted = await _approve_every_row(chat, _start_rows(chat, [{"note": "a"}, {"note": "b"}, {"note": "c"}]))
        group_id = submitted.workflow_run_group_id
        assert group_id is not None
    with as_requester(arming):
        armed = await check_back_on_run_group(chat.ctx, group_id, 1)
    assert isinstance(armed, RunGroupCheckBackSet) and armed.rows_not_final == 3
    await _end_turn_into_history(chat, await _restored_review(chat))
    await _complete_first(chat, group_id, finish)
    model_calls: list[EmberChatRequest] = []
    agent_failures: list[Exception] = []
    api_keys: list[str | None] = []

    async def fake_agent(
        *,
        chat_request: EmberChatRequest,
        persist_canonical_user_message: Callable[[str], Awaitable[None]],
        api_key: str | None,
        **_: object,
    ) -> AgentResult:
        model_calls.append(chat_request)
        api_keys.append(api_key)
        await persist_canonical_user_message(f"{chat_request.message} (screened)")
        if agent_failures:
            raise agent_failures.pop()
        return AgentResult(
            user_response="Two rows finished.",
            updated_workflow=None,
            global_llm_context=None,
            turn_outcome=build_minimal_turn_outcome("Two rows finished.", ResponseKind.ANSWER),
        )

    monkeypatch.setattr(routes, "run_ember_agent", fake_agent)
    monkeypatch.setattr(app.AGENT_FUNCTION, "get_ember_config_for_request", AsyncMock(return_value=EmberConfig()))
    monkeypatch.setattr(group_service, "progress_hook", check_backs.deliver_check_back)
    return CheckBack(group_id, model_calls, agent_failures, api_keys)


async def _sweep() -> None:
    await group_service.deliver_due_progress()
    await asyncio.gather(*group_service._progress_consumers)


async def _subscription(chat: Chat) -> WorkflowRunGroupProgressSubscriptionModel | None:
    async with chat.env.database.Session() as session:
        return (await session.scalars(select(WorkflowRunGroupProgressSubscriptionModel))).first()


async def _rows(chat: Chat) -> list[Any]:
    return await chat.env.database.workflow_params.get_ember_chat_messages(
        workflow_copilot_chat_id=chat.ctx.workflow_copilot_chat_id
    )


async def _check_back_opens_one_product_turn_in_its_chat(chat: Chat, monkeypatch: pytest.MonkeyPatch) -> None:
    check_back = await _armed_check_back(chat, monkeypatch)
    subscription = await _subscription(chat)
    assert subscription is not None
    arm_id = subscription.arm_id

    await _sweep()
    await _sweep()

    assert len(check_back.model_calls) == 1
    request = check_back.model_calls[0]
    assert (request.product_action, request.check_back_workflow_run_group_id) == ("check_back", check_back.group_id)
    rows = await _rows(chat)
    product = [row for row in rows if row.sender == EmberChatSender.PRODUCT]
    reports = [row for row in rows if row.turn_outcome is not None and row.turn_outcome.check_back_arm_id == arm_id]
    assert [row.content for row in product] == [
        routes.CHECK_BACK_TURN_MESSAGE.format(workflow_run_group_id=check_back.group_id)
    ]
    assert [(row.sender, row.content) for row in reports] == [(EmberChatSender.AI, "Two rows finished.")]
    assert await _subscription(chat) is None
    history = await chat.client.get("/history", params={"workflow_copilot_chat_id": chat.ctx.workflow_copilot_chat_id})
    served = [message["turn_outcome"] for message in history.json()["chat_history"] if message["turn_outcome"]]
    assert served and all(outcome.get("check_back_arm_id") is None for outcome in served)


async def _check_back_waits_for_a_running_turn(chat: Chat, monkeypatch: pytest.MonkeyPatch) -> None:
    check_back = await _armed_check_back(chat, monkeypatch)
    repo = chat.env.database.workflow_params
    await repo.start_ember_turn(
        organization_id=RUN_GROUP_ORG,
        workflow_copilot_chat_id=chat.ctx.workflow_copilot_chat_id,
        pending_turn=EmberPendingTurn(turn_id="live", started_at=datetime.now(UTC), cancel_token="live-token"),
        user_message="Still talking",
    )

    await _sweep()

    subscription = await _subscription(chat)
    assert check_back.model_calls == []
    assert subscription is not None and (subscription.claim_token, subscription.failure_count) == (None, 0)
    stored = await repo.get_ember_chat_by_id(RUN_GROUP_ORG, chat.ctx.workflow_copilot_chat_id)
    assert stored is not None and list(stored.pending_turns) == ["live"]

    await repo.clear_pending_ember_turn(RUN_GROUP_ORG, chat.ctx.workflow_copilot_chat_id, "live")
    await _sweep()
    assert len(check_back.model_calls) == 1 and await _subscription(chat) is None


async def _user_turn_stops_a_woken_turn_that_registered_after_its_chat_load(
    chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = chat.env.database.workflow_params
    chat_id = chat.ctx.workflow_copilot_chat_id
    assert chat_id is not None
    await repo.clear_pending_ember_turn(RUN_GROUP_ORG, chat_id, "turn")
    loaded = await repo.get_ember_chat_by_id(RUN_GROUP_ORG, chat_id)
    assert loaded is not None and loaded.pending_turns == {}
    await repo.start_ember_turn(
        RUN_GROUP_ORG,
        chat_id,
        EmberPendingTurn(turn_id="woken", started_at=datetime.now(UTC), cancel_token="woken-token"),
        user_message="",
        sender=EmberChatSender.PRODUCT,
    )

    registered_before: list[EmberPendingTurn] = []
    await repo.start_ember_turn(
        RUN_GROUP_ORG,
        chat_id,
        EmberPendingTurn(turn_id="user", started_at=datetime.now(UTC), cancel_token="user-token"),
        user_message="hello",
        registered_before=registered_before,
    )

    from_load = await routes._turns_a_new_turn_supersedes(
        None, RUN_GROUP_ORG, chat_id, loaded.pending_turns.values(), "user", "user-token"
    )
    after_insert = await routes._turns_a_new_turn_supersedes(
        None, RUN_GROUP_ORG, chat_id, registered_before, "user", "user-token"
    )
    assert from_load == []
    assert [entry.turn_id for entry in after_insert] == ["woken"]


async def _check_back_whose_setter_lost_access_waits_for_it(chat: Chat, monkeypatch: pytest.MonkeyPatch) -> None:
    check_back = await _armed_check_back(chat, monkeypatch)
    real_principal = app.AGENT_FUNCTION.ember_check_back_principal
    real_role = app.AGENT_FUNCTION.enforce_request_role
    monkeypatch.setattr(app.AGENT_FUNCTION, "ember_check_back_principal", AsyncMock(return_value=None))
    for _ in range(group_service.MAX_PROGRESS_DELIVERY_FAILURES + 1):
        await _sweep()
    monkeypatch.setattr(app.AGENT_FUNCTION, "ember_check_back_principal", real_principal)

    async def deny_run_read(
        principal: RequestPrincipal, action: str | None, identity: BearerIdentityStatus | None
    ) -> None:
        if action == "workflow_run.read":
            raise HTTPException(status_code=403, detail="denied")
        await real_role(principal, action, identity)

    monkeypatch.setattr(app.AGENT_FUNCTION, "enforce_request_role", deny_run_read)
    await _sweep()
    monkeypatch.setattr(
        app.AGENT_FUNCTION,
        "enforce_request_role",
        AsyncMock(side_effect=HTTPException(status_code=503, detail="Could not verify your organization role.")),
    )
    await _sweep()

    subscription = await _subscription(chat)
    assert check_back.model_calls == []
    assert subscription is not None and (subscription.claim_token, subscription.failure_count) == (None, 0)
    facts = [row for row in await _rows(chat) if row.sender == EmberChatSender.PRODUCT]
    assert [row.content for row in facts] == [
        check_backs.CHECK_BACK_REFUSED_MESSAGE.format(workflow_run_group_id=check_back.group_id)
    ]

    monkeypatch.setattr(app.AGENT_FUNCTION, "enforce_request_role", real_role)
    await _sweep()
    assert len(check_back.model_calls) == 1 and await _subscription(chat) is None


async def _failed_check_back_turn_is_retried_and_reported_once(chat: Chat, monkeypatch: pytest.MonkeyPatch) -> None:
    check_back = await _armed_check_back(chat, monkeypatch)
    check_back.agent_failures.append(RuntimeError("model unavailable"))

    await _sweep()
    subscription = await _subscription(chat)
    assert subscription is not None and subscription.failure_count == 1

    await _sweep()
    await _sweep()

    arm_id = subscription.arm_id
    delivered = [
        row
        for row in await _rows(chat)
        if row.turn_outcome is not None
        and row.turn_outcome.check_back_arm_id == arm_id
        and row.content == "Two rows finished."
    ]
    assert len(check_back.model_calls) == 2 and len(delivered) == 1
    assert await _subscription(chat) is None


async def _redelivery_after_the_report_opens_no_second_turn(chat: Chat, monkeypatch: pytest.MonkeyPatch) -> None:
    check_back = await _armed_check_back(chat, monkeypatch)
    [first] = await chat.env.database.workflow_run_groups.claim_due_progress(1, timedelta(minutes=20))
    await check_backs.deliver_check_back(first)
    async with chat.env.database.Session() as session:
        await session.execute(
            update(WorkflowRunGroupProgressSubscriptionModel).values(
                claim_expires_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=1)
            )
        )
        await session.commit()

    await _sweep()

    reports = [
        row
        for row in await _rows(chat)
        if row.sender == EmberChatSender.AI
        and row.turn_outcome is not None
        and row.turn_outcome.check_back_arm_id == first.arm_id
    ]
    assert len(check_back.model_calls) == 1 and [row.content for row in reports] == ["Two rows finished."]
    assert reports[0].turn_outcome is not None and reports[0].turn_outcome.copilot_turn_id is not None
    receipts = [row.content for row in await _rows(chat) if row.sender == EmberChatSender.PRODUCT]
    assert receipts == [routes.CHECK_BACK_TURN_MESSAGE.format(workflow_run_group_id=check_back.group_id)]
    assert await _subscription(chat) is None


async def _two_concurrent_sweeps_open_one_turn(chat: Chat, monkeypatch: pytest.MonkeyPatch) -> None:
    check_back = await _armed_check_back(chat, monkeypatch)

    await asyncio.gather(group_service.deliver_due_progress(), group_service.deliver_due_progress())
    await asyncio.gather(*group_service._progress_consumers)

    assert len(check_back.model_calls) == 1 and await _subscription(chat) is None


async def _arm_replaced_during_delivery_opens_no_turn_for_the_old_arm(
    chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    check_back = await _armed_check_back(chat, monkeypatch)
    [old] = await chat.env.database.workflow_run_groups.claim_due_progress(1, group_service.PROGRESS_CLAIM_LEASE)
    with as_requester(USER):
        replaced = await check_back_on_run_group(chat.ctx, check_back.group_id, 1)
    assert isinstance(replaced, RunGroupCheckBackSet) and replaced.replaced_earlier

    await group_service._run_progress_consumer(check_backs.deliver_check_back, old)

    subscription = await _subscription(chat)
    assert check_back.model_calls == []
    assert subscription is not None and subscription.arm_id != old.arm_id and subscription.claim_token is None


async def _stopped_mid_turn_leaves_the_check_back_due(chat: Chat, monkeypatch: pytest.MonkeyPatch) -> None:
    check_back = await _armed_check_back(chat, monkeypatch)
    answering = routes.run_ember_agent
    started = asyncio.Event()

    async def hanging_agent(*, chat_request: EmberChatRequest, **_: object) -> AgentResult:
        check_back.model_calls.append(chat_request)
        started.set()
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    monkeypatch.setattr(routes, "run_ember_agent", hanging_agent)
    await group_service.deliver_due_progress()
    await asyncio.wait_for(started.wait(), 5)

    await group_service.stop_progress_consumers()

    subscription = await _subscription(chat)
    assert subscription is not None and (subscription.claim_token, subscription.failure_count) == (None, 0)
    monkeypatch.setattr(routes, "run_ember_agent", answering)
    await _sweep()
    assert len(check_back.model_calls) == 2 and await _subscription(chat) is None
    receipt = routes.CHECK_BACK_TURN_MESSAGE.format(workflow_run_group_id=check_back.group_id)
    rows = await _rows(chat)
    assert [row.content for row in rows if row.sender == EmberChatSender.PRODUCT] == [receipt, receipt]
    assert all(row.content != routes.UNSCREENED_MESSAGE_PLACEHOLDER for row in rows)


async def _check_back_whose_org_key_is_no_longer_valid_is_refused_once(
    chat: Chat, monkeypatch: pytest.MonkeyPatch, *, expired: bool
) -> None:
    arming = await _org_key(chat, "sk-arming-key")
    assert arming.api_key_token_id is not None
    check_back = await _armed_check_back(chat, monkeypatch, arming=arming)
    if expired:
        async with chat.env.database.Session() as session:
            await session.execute(
                update(OrganizationAuthTokenModel)
                .where(OrganizationAuthTokenModel.id == arming.api_key_token_id)
                .values(expires_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=1))
            )
            await session.commit()
    else:
        await chat.env.database.organizations.invalidate_org_auth_token(
            RUN_GROUP_ORG, OrganizationAuthTokenType.api, arming.api_key_token_id
        )
    await _org_key(chat, "sk-another-valid-key")

    await _sweep()
    await _sweep()

    assert check_back.model_calls == []
    facts = [row.content for row in await _rows(chat) if row.sender == EmberChatSender.PRODUCT]
    assert facts == [check_backs.CHECK_BACK_KEY_INVALID_MESSAGE.format(workflow_run_group_id=check_back.group_id)]
    assert await _subscription(chat) is None


async def _named_org_key_arms_and_delivers_with_its_own_key(chat: Chat, monkeypatch: pytest.MonkeyPatch) -> None:
    arming = await _org_key(chat, "sk-named-arming-key")
    await _org_key(chat, "sk-newer-default-key")
    check_back = await _armed_check_back(chat, monkeypatch, arming=arming)
    subscription = await _subscription(chat)
    assert subscription is not None
    assert (subscription.initiated_by_user_id, subscription.initiated_by_api_key_id) == (None, arming.api_key_token_id)

    await _sweep()

    assert check_back.api_keys == ["sk-named-arming-key"] and await _subscription(chat) is None


async def _recovery_sweep_delivers_with_no_client(chat: Chat, monkeypatch: pytest.MonkeyPatch) -> None:
    check_back = await _armed_check_back(chat, monkeypatch)

    await group_service.recover_workflow_run_groups()
    await asyncio.gather(*group_service._progress_consumers)

    assert len(check_back.model_calls) == 1 and await _subscription(chat) is None


async def _recovery_without_a_hook_claims_nothing(chat: Chat, monkeypatch: pytest.MonkeyPatch) -> None:
    check_back = await _armed_check_back(chat, monkeypatch)
    monkeypatch.setattr(group_service, "progress_hook", None)

    await group_service.recover_workflow_run_groups()

    subscription = await _subscription(chat)
    assert check_back.model_calls == [] and group_service._progress_consumers == set()
    assert subscription is not None and subscription.claim_token is None


async def _check_back_turn_never_auto_accepts_a_draft(chat: Chat, monkeypatch: pytest.MonkeyPatch) -> None:
    check_back = await _armed_check_back(chat, monkeypatch, finish=3)
    await chat.env.database.workflow_params.update_ember_chat(
        workflow_copilot_chat_id=chat.ctx.workflow_copilot_chat_id, organization_id=RUN_GROUP_ORG, auto_accept=True
    )
    saved = await chat.env.database.workflows.get_workflow("wf_1")
    assert saved is not None
    drafted = saved.model_copy(update={"title": "Drafted while nobody watched"})

    async def drafting_agent(*, chat_request: EmberChatRequest, **_: object) -> AgentResult:
        check_back.model_calls.append(chat_request)
        return AgentResult(
            user_response="Drafted a fix.",
            updated_workflow=drafted,
            global_llm_context=None,
            workflow_yaml=workflow_to_authoring_yaml(drafted),
            proposal_disposition="auto_applicable",
            has_staged_proposal=True,
            staged_workflow=drafted,
            turn_outcome=build_minimal_turn_outcome("Drafted a fix.", ResponseKind.BUILD),
        )

    monkeypatch.setattr(routes, "run_ember_agent", drafting_agent)

    await _sweep()

    assert len(check_back.model_calls) == 1
    async with chat.env.database.Session() as session:
        versions = (
            await session.execute(
                select(WorkflowModel.title, WorkflowModel.requested_by).where(
                    WorkflowModel.workflow_permanent_id == RUN_GROUP_WPID
                )
            )
        ).all()
    assert [tuple(version) for version in versions] == [("Workflow", saved.requested_by)]


async def _only_a_person_or_the_org_key_sets_a_check_back(chat: Chat, principal: RequestPrincipal) -> None:
    with as_requester(USER):
        submitted = await _approve_every_row(chat, _start_rows(chat, [{"note": "a"}, {"note": "b"}]))
    group_id = submitted.workflow_run_group_id
    assert group_id is not None

    with as_requester(principal):
        result = await check_back_on_run_group(chat.ctx, group_id, 1)

    assert isinstance(result, AccountGroupRefusal) and "No check-back was set" in result.error
    assert await _subscription(chat) is None


async def _arming_a_finished_or_overshot_group_is_a_fact(chat: Chat, after: int | None) -> None:
    with as_requester(USER):
        submitted = await _approve_every_row(chat, _start_rows(chat, [{"note": "a"}, {"note": "b"}], at_once=2))
    group_id = submitted.workflow_run_group_id
    assert group_id is not None
    if after is None:
        await _complete_first(chat, group_id, 2)

    with as_requester(USER):
        result = await check_back_on_run_group(chat.ctx, group_id, after)

    assert isinstance(result, AccountGroupRefusal)
    assert ("already has a final outcome" in result.error) is (after is None)
    assert await _subscription(chat) is None


async def _held_group_resumes_only_for_its_submitter_and_cancels_from_its_chat(
    chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    submitted = await _approve_every_row(chat, _start_rows(chat, [{"note": "a"}, {"note": "b"}], at_once=1))
    group_id = submitted.workflow_run_group_id
    assert group_id is not None
    with as_requester(ORG_KEY):
        held = await hold_account_group(chat.ctx, group_id)
    assert isinstance(held, AccountGroupState) and held.status == WorkflowRunGroupStatus.paused

    with as_requester(USER):
        refused = await resume_account_group(chat.ctx, tool_call_id="call-resume", workflow_run_group_id=group_id)
    assert isinstance(refused, AccountGroupRefusal) and "only whoever started" in refused.error
    shown = [chat.frames.get_nowait() for _ in range(chat.frames.qsize())]
    assert all(frame["type"] != "question_required" for frame in shown)

    with as_requester(ORG_KEY):
        task = asyncio.create_task(
            cancel_account_group(chat.ctx, tool_call_id="call-cancel", workflow_run_group_id=group_id)
        )
        card = await _card(chat)
        assert await _decide(chat, card, {"approved": True, "credential_ids": []}) == 200
        canceled = await asyncio.wait_for(task, 5)
    assert isinstance(canceled, AccountGroupState) and canceled.cancel_approved is True
    items = await chat.env.database.workflow_run_groups.get_items(group_id)
    assert all(item.state != WorkflowRunGroupItemState.pending for item in items)


async def _group_naming_this_chat_without_its_review_is_not_controlled_here(
    chat: Chat, _: pytest.MonkeyPatch, control: str
) -> None:
    forged = await group_service.submit_workflow_run_group(
        chat.env.organization,
        WorkflowRunGroupCreateRequest(
            workflow_id=RUN_GROUP_WPID,
            submission_key=f"{account_groups.account_group_key_prefix(chat.ctx.workflow_copilot_chat_id)}forged:hash",
            items=[WorkflowRunGroupItemRequest(key=key, parameters={"note": key}) for key in ("a", "b")],
            max_concurrency=1,
        ),
    )
    group_id = forged.workflow_run_group_id
    expected = WorkflowRunGroupStatus.active
    if control == "resume":
        expected = (await group_service.hold_workflow_run_group(group_id, RUN_GROUP_ORG)).status
    with as_requester(USER):
        if control == "hold":
            result = await hold_account_group(chat.ctx, group_id)
        elif control == "cancel":
            result = await cancel_account_group(chat.ctx, tool_call_id="call-cancel", workflow_run_group_id=group_id)
        elif control == "resume":
            result = await resume_account_group(chat.ctx, tool_call_id="call-resume", workflow_run_group_id=group_id)
        else:
            result = await check_back_on_run_group(chat.ctx, group_id, 1)

    assert isinstance(result, AccountGroupRefusal) and "approval of group" in result.error
    shown = [chat.frames.get_nowait() for _ in range(chat.frames.qsize())]
    assert all(frame["type"] != "question_required" for frame in shown)
    group = await group_service.get_workflow_run_group(group_id, RUN_GROUP_ORG)
    assert group.status == expected and await _subscription(chat) is None


async def _resume_approved_after_its_run_grant_was_revoked_starts_nothing(
    chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    submitted = await _approve_every_row(chat, _start_rows(chat, [{"note": "a"}, {"note": "b"}], at_once=1))
    group_id = submitted.workflow_run_group_id
    assert group_id is not None
    with as_requester(ORG_KEY):
        assert isinstance(await hold_account_group(chat.ctx, group_id), AccountGroupState)
        task = asyncio.create_task(
            resume_account_group(chat.ctx, tool_call_id="call-resume", workflow_run_group_id=group_id)
        )
    card = await _card(chat)
    runs_before = await _run_count(chat)
    real_role = app.AGENT_FUNCTION.enforce_request_role

    async def deny_run(principal: RequestPrincipal, action: str | None, identity: BearerIdentityStatus | None) -> None:
        if action == "workflow.run":
            raise HTTPException(status_code=403, detail="Forbidden")
        await real_role(principal, action, identity)

    monkeypatch.setattr(app.AGENT_FUNCTION, "enforce_request_role", deny_run)
    with as_requester(ORG_KEY):
        assert await _decide(chat, card, {"approved": True, "credential_ids": []}) == 403
    monkeypatch.setattr(app.AGENT_FUNCTION, "enforce_request_role", real_role)
    with as_requester(ORG_KEY):
        assert await _decide(chat, card, {"approved": False}) == 200
    result = await asyncio.wait_for(task, 5)

    assert isinstance(result, AccountGroupState) and result.resume_approved is False
    group = await group_service.get_workflow_run_group(group_id, RUN_GROUP_ORG)
    assert group.status == WorkflowRunGroupStatus.paused and await _run_count(chat) == runs_before


async def _woken_turn_the_user_stopped_is_not_opened_again(chat: Chat, monkeypatch: pytest.MonkeyPatch) -> None:
    check_back = await _armed_check_back(chat, monkeypatch)

    async def stopped_agent(*, chat_request: EmberChatRequest, **_: object) -> AgentResult:
        check_back.model_calls.append(chat_request)
        stopped = build_minimal_turn_outcome("Stopped.", ResponseKind.RECOVER).model_copy(
            update={"terminal_reason": CANCEL_TERMINAL_REASON}
        )
        return AgentResult(
            user_response="Stopped.", updated_workflow=None, global_llm_context=None, turn_outcome=stopped
        )

    monkeypatch.setattr(routes, "run_ember_agent", stopped_agent)
    await _sweep()
    await _sweep()

    assert len(check_back.model_calls) == 1 and await _subscription(chat) is None


async def _stale_turn_in_another_chat_on_the_workflow_does_not_hold_it(
    chat: Chat, monkeypatch: pytest.MonkeyPatch
) -> None:
    check_back = await _armed_check_back(chat, monkeypatch)
    repo = chat.env.database.workflow_params
    this_chat = await repo.get_ember_chat_by_id(RUN_GROUP_ORG, chat.ctx.workflow_copilot_chat_id)
    assert this_chat is not None
    other = await repo.create_ember_chat(RUN_GROUP_ORG, this_chat.workflow_permanent_id)
    await repo.start_ember_turn(
        RUN_GROUP_ORG,
        other.workflow_copilot_chat_id,
        EmberPendingTurn(turn_id="dead", started_at=datetime.now(UTC) - timedelta(days=1), cancel_token="dead-token"),
        user_message="left behind by a process that died",
    )

    await _sweep()

    assert len(check_back.model_calls) == 1 and await _subscription(chat) is None


async def _last_failed_try_leaves_a_note_in_the_chat(chat: Chat, monkeypatch: pytest.MonkeyPatch) -> None:
    check_back = await _armed_check_back(chat, monkeypatch)
    async with chat.env.database.Session() as session:
        await session.execute(
            update(WorkflowRunGroupProgressSubscriptionModel).values(
                failure_count=group_service.MAX_PROGRESS_DELIVERY_FAILURES - 1
            )
        )
        await session.commit()
    check_back.agent_failures.append(RuntimeError("model unavailable"))

    await _sweep()

    notes = [
        row.content
        for row in await _rows(chat)
        if row.turn_outcome is not None
        and row.turn_outcome.terminal_reason == check_backs.CHECK_BACK_DROPPED_TERMINAL_REASON
    ]
    assert notes == [
        check_backs.CHECK_BACK_DROPPED_MESSAGE.format(
            workflow_run_group_id=check_back.group_id, failures=group_service.MAX_PROGRESS_DELIVERY_FAILURES
        )
    ]
    assert await _subscription(chat) is None


_CHECK_BACK_CASES: dict[str, Callable[[Chat, pytest.MonkeyPatch], Awaitable[None]]] = {
    "user_stopped_woken_turn_is_delivered": _woken_turn_the_user_stopped_is_not_opened_again,
    "stale_turn_in_another_chat": _stale_turn_in_another_chat_on_the_workflow_does_not_hold_it,
    "last_failed_try_leaves_a_note": _last_failed_try_leaves_a_note_in_the_chat,
    "opens_one_product_turn_in_its_chat": _check_back_opens_one_product_turn_in_its_chat,
    "waits_for_a_running_turn": _check_back_waits_for_a_running_turn,
    "user_turn_stops_a_woken_turn_registered_after_its_load": (
        _user_turn_stops_a_woken_turn_that_registered_after_its_chat_load
    ),
    "setter_lost_access": _check_back_whose_setter_lost_access_waits_for_it,
    "failed_turn_retried": _failed_check_back_turn_is_retried_and_reported_once,
    "redelivered_after_its_report": _redelivery_after_the_report_opens_no_second_turn,
    "two_concurrent_sweeps": _two_concurrent_sweeps_open_one_turn,
    "replacement_during_delivery": _arm_replaced_during_delivery_opens_no_turn_for_the_old_arm,
    "interrupted_stays_due": _stopped_mid_turn_leaves_the_check_back_due,
    "org_key_revoked": lambda chat, mp: _check_back_whose_org_key_is_no_longer_valid_is_refused_once(
        chat, mp, expired=False
    ),
    "org_key_expired": lambda chat, mp: _check_back_whose_org_key_is_no_longer_valid_is_refused_once(
        chat, mp, expired=True
    ),
    "named_key_arms_and_delivers": _named_org_key_arms_and_delivers_with_its_own_key,
    "oss_recover_loop_driver": _recovery_sweep_delivers_with_no_client,
    "no_hook_claims_nothing": _recovery_without_a_hook_claims_nothing,
    "never_auto_accepts": _check_back_turn_never_auto_accepts_a_draft,
    "armed_by_org_key_with_no_id": lambda chat, _: _only_a_person_or_the_org_key_sets_a_check_back(chat, ORG_KEY),
    "armed_while_impersonated": lambda chat, _: _only_a_person_or_the_org_key_sets_a_check_back(
        chat, RequestPrincipal(RUN_GROUP_ORG, AuthKind.bearer, "user_1", impersonator_user_id="staff_1")
    ),
    "armed_by_scoped_key": lambda chat, _: _only_a_person_or_the_org_key_sets_a_check_back(
        chat,
        RequestPrincipal(
            RUN_GROUP_ORG,
            AuthKind.scoped_api_key_and_bearer,
            "user_1",
            api_key_token_id="tok_1",
            api_key_access_mode="scoped",
        ),
    ),
    "armed_on_a_finished_group": lambda chat, _: _arming_a_finished_or_overshot_group_is_a_fact(chat, None),
    "armed_past_the_unfinished_rows": lambda chat, _: _arming_a_finished_or_overshot_group_is_a_fact(chat, 5),
    "held_group_resume_and_cancel": _held_group_resumes_only_for_its_submitter_and_cancels_from_its_chat,
    "resume_run_grant_revoked_while_its_card_waits": _resume_approved_after_its_run_grant_was_revoked_starts_nothing,
    **{
        f"{control}_refused_without_its_review": partial(
            _group_naming_this_chat_without_its_review_is_not_controlled_here, control=control
        )
        for control in ("hold", "cancel", "resume", "check_back")
    },
}


@pytest.mark.asyncio
@pytest.mark.parametrize("case", list(_CHECK_BACK_CASES))
async def test_run_group_check_backs_and_held_group_controls(
    chat: Chat, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    await _CHECK_BACK_CASES[case](chat, monkeypatch)

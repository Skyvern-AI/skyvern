import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine

from skyvern.forge import app
from skyvern.forge.sdk.cache.local import LocalCache
from skyvern.forge.sdk.db import repositories
from skyvern.forge.sdk.db.base_alchemy_db import BaseAlchemyDB
from skyvern.forge.sdk.db.repositories.workflow_parameters import WorkflowParametersRepository
from skyvern.forge.sdk.db.repositories.workflows import WorkflowsRepository
from skyvern.forge.sdk.ember.ask_user import (
    DETACHED_QUESTION_CLIENT_GRACE,
    QUESTION_CLIENT_GRACE,
    AskUserArguments,
    QuestionAnswer,
    QuestionInteraction,
    QuestionResponse,
    ask_user,
    create_question_interaction,
    resolve_question_response,
)
from skyvern.forge.sdk.ember.context import EmberContext, record_approved_credentials_in_global_llm_context
from skyvern.forge.sdk.ember.human_input_wait import HumanInputWait, pause_human_input
from skyvern.forge.sdk.ember.output_utils import summarize_tool_result
from skyvern.forge.sdk.ember.request_policy import (
    RequestPolicy,
    _prior_approved_connection_ids,
    _RawSecretSafetyScreen,
)
from skyvern.forge.sdk.ember.tools import ask_user_tool, ember_native_tools, workflow_copy
from skyvern.forge.sdk.integrations.connected_accounts import IncompleteConnectionRead, OrgConnection
from skyvern.forge.sdk.routes import ember as ember_routes
from skyvern.forge.sdk.schemas.ember import EmberPendingTurn
from skyvern.forge.sdk.schemas.ember_turn_outcome import ConnectedAccountChoice
from skyvern.forge.sdk.services.request_principal import AuthKind, RequestPrincipal


def test_questions_preserve_content_and_correlate_answers_by_id():
    parts = [
        {"prompt": "What should I send you?", "choices": ["Send me the receipt", "No email"]},
        {"prompt": "Which actions should this workflow never take?", "choices": ["Send an email", "Delete a file"]},
        {"prompt": "Pick", "choices": [f"Option {i}" for i in range(9)]},
        {"prompt": "x" * 201, "choices": ["y" * 201]},
        {"prompt": "Which format?", "choices": ["PDF"]},
        {"prompt": "Which format?", "choices": ["CSV"]},
        *[{"prompt": f"Question {i}", "choices": []} for i in range(9)],
    ]
    interaction = create_question_interaction(
        AskUserArguments.model_validate({"parts": parts}), turn_id="turn", tool_call_id="call"
    )
    persisted = type(interaction).model_validate_json(interaction.model_dump_json())
    assert [part.prompt for part in persisted.parts] == [part["prompt"] for part in parts]
    assert [[choice.text for choice in part.choices] for part in persisted.parts] == [part["choices"] for part in parts]
    assert len({part.part_id for part in persisted.parts}) == len(parts)
    second_twin = persisted.parts[5]
    resolved = resolve_question_response(
        persisted,
        QuestionResponse(
            answers=[QuestionAnswer(part_id=second_twin.part_id, choice_id=second_twin.choices[0].choice_id)]
        ),
    )
    result = resolved.tool_result()
    assert result["tool_call_id"] == "call"
    assert result["parts"][4]["status"] == "unanswered"
    assert result["parts"][5]["status"] == "answered"
    assert result["parts"][5]["choice"]["text"] == "CSV"


def test_recommended_choice_leads_and_only_one_is_marked():
    interaction = create_question_interaction(
        AskUserArguments.model_validate(
            {
                "parts": [
                    {
                        "prompt": "Which restaurant?",
                        "choices": [
                            {"text": "Choose another restaurant"},
                            {"text": "Use the saved restaurant", "recommended": True},
                            {"text": "Use the last order", "recommended": True},
                        ],
                    },
                    {"prompt": "Size?", "choices": ["Large"]},
                ]
            }
        ),
        turn_id="turn",
        tool_call_id="call",
    )
    persisted = type(interaction).model_validate_json(interaction.model_dump_json())
    assert [(choice.text, choice.recommended) for choice in persisted.parts[0].choices] == [
        ("Use the saved restaurant", True),
        ("Choose another restaurant", False),
        ("Use the last order", False),
    ]
    # Unrecommended choices keep today's stored shape.
    assert persisted.parts[1].choices[0].model_dump().keys() == {"choice_id", "text"}


_FIELD_NAME_PARTS = [
    {
        "prompt": "Name the field?",
        "choices": [{"text": "title"}, {"text": "heading", "recommended": True}, {"text": "main_heading"}],
    },
    {"prompt": "Which day?", "choices": ["Monday", "Friday"]},
    {"prompt": "Which inbox?", "choices": [{"text": "Work", "recommended": True, "connection_id": "conn_work"}]},
]


@pytest.mark.parametrize(
    "skipped,text,parts,marked",
    [
        (True, None, [{"prompt": "Which day?"}], []),
        (False, "why do you need this?", [{"prompt": "Which day?"}], None),
        (True, None, _FIELD_NAME_PARTS, ["heading"]),
        (False, None, _FIELD_NAME_PARTS, None),
    ],
)
def test_skip_and_composer_text_are_observations(skipped, text, parts, marked):
    pending = create_question_interaction(
        AskUserArguments.model_validate({"parts": parts}),
        turn_id="turn",
        tool_call_id="call",
        marked_accounts={"conn_work": ConnectedAccountChoice(connection_id="conn_work", name="Work", state="active")},
    )
    resolved = resolve_question_response(pending, QuestionResponse(skipped=skipped, text=text))
    result = resolved.tool_result()
    assert resolved.status == "resolved"
    assert result["skipped"] is skipped
    assert result["text"] == text
    assert result["parts"][0]["status"] == "unanswered"
    assert pending.status == "pending"
    if marked is None:
        assert "facts" not in result
    else:
        assert len(result["facts"]) == 2 + bool(marked)
        assert result["facts"][-1] == "Skipping approves no saved login or connected account."
        assert all(choice in result["facts"][1] for choice in marked)
        assert not any("Work" in fact for fact in result["facts"])


@pytest.mark.parametrize(
    "detail_prompt,text,status",
    [
        ("Which one?", None, "detail_missing"),
        ("Which one?", "  ", "detail_missing"),
        ("Which one?", "Corner pizzeria", "answered"),
        ("", None, "answered"),
        ("   ", None, "answered"),
        ("\n", None, "answered"),
    ],
)
def test_a_detail_choice_sent_without_its_detail_reports_it_missing(detail_prompt, text, status):
    # A client that predates detail_prompt can send the choice alone; the model must see that. A blank prompt is
    # no prompt, since it would hold Next behind an instruction the user cannot see.
    pending = create_question_interaction(
        AskUserArguments.model_validate(
            {"parts": [{"prompt": "Where from?", "choices": [{"text": "Another", "detail_prompt": detail_prompt}]}]}
        ),
        turn_id="turn",
        tool_call_id="call",
    )
    part = pending.parts[0]
    answer = QuestionAnswer(part_id=part.part_id, choice_id=part.choices[0].choice_id, text=text)
    result = resolve_question_response(pending, QuestionResponse(answers=[answer])).tool_result()
    assert result["parts"][0]["status"] == status
    assert result["parts"][0]["choice"].get("detail_prompt") == (detail_prompt.strip() or None)


def test_response_cannot_attribute_a_foreign_choice_or_part():
    pending = create_question_interaction(
        AskUserArguments.model_validate(
            {
                "parts": [
                    {"prompt": "Which day?", "choices": ["Monday"]},
                    {"prompt": "Which day?", "choices": ["Friday"]},
                ]
            }
        ),
        turn_id="turn",
        tool_call_id="call",
    )
    with pytest.raises(ValueError, match="choice"):
        resolve_question_response(
            pending,
            QuestionResponse(
                answers=[
                    QuestionAnswer(
                        part_id=pending.parts[0].part_id,
                        choice_id=pending.parts[1].choices[0].choice_id,
                    )
                ]
            ),
        )
    with pytest.raises(ValueError, match="part"):
        resolve_question_response(
            pending, QuestionResponse(answers=[QuestionAnswer(part_id="foreign", text="Tuesday")])
        )
    answer = QuestionAnswer(part_id=pending.parts[0].part_id, text="Tuesday")
    with pytest.raises(ValueError, match="duplicate"):
        resolve_question_response(pending, QuestionResponse(answers=[answer, answer]))


def test_question_secret_screen_preserves_safe_content():
    secret = "sk-proj-" + "aB3dE5fG7hJ9kL2mN4pQ6rS8tU0vW1xY" * 3
    interaction = create_question_interaction(
        AskUserArguments.model_validate(
            {
                "parts": [
                    {
                        "prompt": f"Use token {secret}?",
                        "choices": ["Send me the receipt", {"text": "Use another", "detail_prompt": f"Not {secret}?"}],
                    }
                ]
            }
        ),
        turn_id="turn",
        tool_call_id="call",
    )
    assert secret not in json.dumps(interaction.model_dump(mode="json"))
    assert interaction.parts[0].choices[0].text == "Send me the receipt"


async def setup_question_chat(sqlite_engine, monkeypatch, question_client_grace_seconds=None):
    from fastapi import FastAPI, Request
    from httpx import ASGITransport, AsyncClient

    from skyvern.forge import app
    from skyvern.forge.sdk.routes import ember as routes
    from skyvern.forge.sdk.schemas.organizations import Organization

    # SQLite ignores FOR UPDATE and pysqlite delays BEGIN until the first write, so a locked read-modify-write can
    # overwrite a concurrent commit. BEGIN IMMEDIATE takes the write lock when each transaction starts, in place of
    # the Postgres row lock.
    @event.listens_for(sqlite_engine.sync_engine, "connect")
    def _driver_skips_begin(dbapi_connection, _record):
        dbapi_connection.isolation_level = None

    @event.listens_for(sqlite_engine.sync_engine, "begin")
    def _begin_with_write_lock(connection):
        connection.exec_driver_sql("BEGIN IMMEDIATE")

    db = BaseAlchemyDB(sqlite_engine)
    repo = WorkflowParametersRepository(db.Session)
    monkeypatch.setattr(app.DATABASE, "workflow_params", repo)
    monkeypatch.setattr(app, "CACHE", None)
    monkeypatch.setattr(
        routes,
        "resolve_raw_secret_safety_handler",
        AsyncMock(return_value=AsyncMock(return_value={"version": "1", "state": "clean", "citations": []})),
    )
    monkeypatch.setattr("skyvern.forge.sdk.ember.ask_user.QUESTION_POLL_SECONDS", 0.01)
    chat = await repo.create_ember_chat(organization_id="org", workflow_permanent_id="workflow")
    await repo.start_ember_turn(
        organization_id="org",
        workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
        pending_turn=EmberPendingTurn(
            turn_id="turn",
            started_at=datetime.now(UTC),
            cancel_token="stop",
            question_client_grace_seconds=question_client_grace_seconds,
        ),
        user_message="Ask about the invoice format",
    )
    api = FastAPI()

    async def organization(request: Request):
        return Organization(
            organization_id=request.headers.get("test-org", "org"),
            organization_name="Fixture",
            created_at=datetime.now(UTC),
            modified_at=datetime.now(UTC),
        )

    api.dependency_overrides[routes.org_auth_service.get_current_org] = organization
    api.dependency_overrides[routes.org_auth_service.get_current_org_for_credential_routes] = organization
    api.add_api_route("/reply", routes.ember_question_response, methods=["POST"])
    api.add_api_route("/history", routes.ember_chat_history, methods=["GET"])
    api.add_api_route("/cancel", routes.ember_cancel, methods=["POST"], status_code=204)
    api.add_api_route("/steer", routes.ember_steer, methods=["POST"])
    client = AsyncClient(transport=ASGITransport(app=api), base_url="http://fixture")
    frames = asyncio.Queue()
    ctx = EmberContext(
        organization_id="org",
        workflow_id="workflow",
        workflow_permanent_id="workflow",
        workflow_yaml="",
        browser_session_id=None,
        stream=None,
        api_key="",
        turn_id="turn",
        workflow_copilot_chat_id=chat.workflow_copilot_chat_id,
        ember_cancel_token="stop",
    )
    ctx.stream = SimpleNamespace(send=frames.put)
    return repo, client, ctx, frames


@pytest.mark.asyncio
@pytest.mark.parametrize("form", ["choice", "text", "both", "partial", "skip"])
async def test_actual_handler_reply_endpoint_and_reloaded_history(sqlite_engine: AsyncEngine, monkeypatch, form):
    repo, client, ctx, frames = await setup_question_chat(sqlite_engine, monkeypatch)
    args = AskUserArguments.model_validate(
        {
            "parts": [
                {"prompt": "Which format?", "choices": ["PDF"]},
                {"prompt": "Which format?", "choices": ["Email", "CSV"]},
                {"prompt": "What should I send you?", "choices": ["Send me the receipt", "No email"]},
                {
                    "prompt": "Which actions should this workflow never take?",
                    "choices": ["Send an email", "Delete a file"],
                },
                {"prompt": "Which days should this workflow never run?", "choices": ["Saturday", "Sunday"]},
                {
                    "prompt": "Should ask_user explain the workflow run wr_fixture and session bs_fixture?",
                    "choices": ["Explain execute_workflow", "Show the recovery_hint"],
                },
                {"prompt": "x" * 201, "choices": ["y" * 201]},
                {"prompt": "Which option?", "choices": [f"Option {i}" for i in range(9)]},
                {"prompt": "Ninth question", "choices": []},
            ]
        }
    )
    async with client:
        task = asyncio.create_task(ask_user(ctx, args, "first-call"))
        try:
            frame = await asyncio.wait_for(frames.get(), 5)
            question = frame["interactions"][0]
            assert frame["type"] == "question_required"
            assert frame["cancel_token"] == "stop"
            assert [part["prompt"] for part in question["parts"]] == [part.prompt for part in args.parts]
            assert [[choice["text"] for choice in part["choices"]] for part in question["parts"]] == [
                [choice.text for choice in part.choices] for part in args.parts
            ]
            # Reload the saved record while the same handler is still waiting.
            history = await client.get("/history", params={"workflow_copilot_chat_id": ctx.workflow_copilot_chat_id})
            assert history.status_code == 200
            assert history.json()["question_interactions"] == [question]
            second = question["parts"][1]
            submitted = {}
            if form in {"choice", "both", "partial"}:
                submitted["answers"] = [{"part_id": second["part_id"], "choice_id": second["choices"][0]["choice_id"]}]
            if form in {"text", "both"}:
                submitted["text"] = "Do not email it.\nLet me download it instead."
            if form == "skip":
                submitted["skipped"] = True
            body = {
                "workflow_copilot_chat_id": ctx.workflow_copilot_chat_id,
                "interaction_id": question["interaction_id"],
                **submitted,
            }
            foreign = await client.post("/reply", json=body, headers={"test-org": "foreign"})
            assert foreign.status_code == 404
            other = await repo.create_ember_chat(organization_id="org", workflow_permanent_id="workflow")
            wrong_chat = await client.post(
                "/reply", json={**body, "workflow_copilot_chat_id": other.workflow_copilot_chat_id}
            )
            assert wrong_chat.status_code == 404
            accepted = await client.post("/reply", json=body)
            assert accepted.status_code == 200, accepted.text
            duplicate = await client.post("/reply", json={**body, "text": "Changed retry"} if form != "skip" else body)
            assert duplicate.json() == accepted.json()
            result = await asyncio.wait_for(task, 5)
            assert result["ok"] is True
            # The turn has no recorded starter, and this answer came without a person, so it is the starter's.
            assert not ctx.steered_by_another
            assert summarize_tool_result("ask_user", result, for_display=True) == "OK"
            assert result["tool_call_id"] == "first-call"
            assert result["parts"][0]["status"] == "unanswered"
            if "answers" in submitted:
                assert result["parts"][1]["choice"]["text"] == "Email"
            assert result["text"] == submitted.get("text")
            assert result["skipped"] == (form == "skip")
            resolved_frame = await frames.get()
            assert resolved_frame["type"] == "question_resolved"
            assert frames.empty()
            history = await client.get("/history", params={"workflow_copilot_chat_id": ctx.workflow_copilot_chat_id})
            assert history.json()["question_interactions"] == [accepted.json()]
            # The same handler can ask again; no application-level interview veto.
            task = asyncio.create_task(ask_user(ctx, args, "second-call"))
            next_frame = await asyncio.wait_for(frames.get(), 5)
            followup = next_frame["interactions"][0]
            # A signed-in member's answer is someone else's: it marks the turn, as another person's message does.
            monkeypatch.setattr(
                ember_routes,
                "get_request_principal",
                lambda: RequestPrincipal("org", AuthKind.bearer, "user_member", "org:member"),
            )
            reply = await client.post(
                "/reply",
                json={
                    "workflow_copilot_chat_id": ctx.workflow_copilot_chat_id,
                    "interaction_id": followup["interaction_id"],
                    "skipped": True,
                },
            )
            assert reply.status_code == 200
            assert (await asyncio.wait_for(task, 5))["tool_call_id"] == "second-call"
            assert ctx.steered_by_another
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


def _account(connection_id: str, state: str = "active", provider: str = "google") -> OrgConnection:
    return OrgConnection(connection_id, provider, connection_id.title(), None, state, ())


@pytest.mark.asyncio
@pytest.mark.parametrize("read_at_pick", ["active", "revoked", "google_unread", "lookup_raises"])
async def test_account_part_lists_server_rows_and_records_a_still_active_pick(
    sqlite_engine: AsyncEngine, monkeypatch, read_at_pick
):
    _repo, client, ctx, frames = await setup_question_chat(sqlite_engine, monkeypatch)
    rows = [
        _account("goac_a"),
        _account("goac_b"),
        _account("goac_off", "error"),
        _account("moac_x", provider="microsoft"),
    ]
    read = AsyncMock(return_value=rows)
    monkeypatch.setattr("skyvern.forge.sdk.ember.ask_user.org_connections", read)
    monkeypatch.setattr("skyvern.forge.sdk.integrations.connected_accounts.org_connections", read)
    with pytest.raises(ValueError, match="no choices"):
        AskUserArguments.model_validate(
            {"parts": [{"prompt": "Which?", "choices": ["goac_b"], "account_provider": "google"}]}
        )
    args = AskUserArguments.model_validate(
        {"parts": [{"prompt": "Which sheet?"}, {"prompt": "Which account?", "account_provider": "google"}]}
    )
    assert (await ask_user(ctx, args, "call"))["status"] == "unsupported"
    for supported in (False, True):
        tools = ember_native_tools(
            supports_question_tool=True,
            browser_code_available=False,
            run_tools_available=True,
            supports_account_question_part=supported,
        )
        tool = next(tool for tool in tools if tool.name == ask_user_tool.name)
        assert ("account_provider" in tool.params_json_schema["$defs"]["QuestionInput"]["properties"]) is supported
        assert ("connection_id" in tool.params_json_schema["$defs"]["QuestionChoiceInput"]["properties"]) is supported
        assert ("account_provider" in tool.description) is supported
    marked = AskUserArguments.model_validate(
        {"parts": [{"prompt": "Write it?", "choices": [{"text": "Yes, continue", "connection_id": "goac_a"}]}]}
    )
    assert (await ask_user(ctx, marked, "call"))["status"] == "unsupported"
    ctx.client_supports_account_question_part = True
    read.side_effect = IncompleteConnectionRead([], frozenset({"google"}))
    assert (await ask_user(ctx, args, "call"))["status"] == "lookup_failed"
    read.side_effect = None
    read.return_value = [_account("goac_off", "error")]
    assert (await ask_user(ctx, args, "call"))["status"] == "no_active_account"
    inactive_mark = AskUserArguments.model_validate(
        {"parts": [{"prompt": "Write it?", "choices": [{"text": "Yes, continue", "connection_id": "goac_off"}]}]}
    )
    assert (await ask_user(ctx, inactive_mark, "call"))["status"] == "unknown_account"
    read.return_value = rows
    per_user_mark = AskUserArguments.model_validate(
        {"parts": [{"prompt": "Write it?", "choices": [{"text": "Yes, continue", "connection_id": "moac_x"}]}]}
    )
    assert (await ask_user(ctx, per_user_mark, "call"))["status"] == "unknown_account"
    read.return_value = [_account("goac_off", "error")]
    assert frames.empty()
    at_pick = {
        "active": rows,
        "revoked": [_account("goac_a", "error")],
        "google_unread": IncompleteConnectionRead([_account("moac_x", provider="microsoft")], frozenset({"google"})),
        "lookup_raises": RuntimeError("database unavailable"),
    }[read_at_pick]
    read.side_effect = [rows, at_pick]
    ctx.request_policy = RequestPolicy(run_approved_connection_ids=["goac_a"], reads_only_connection_ids=["goac_a"])
    async with client:
        task = asyncio.create_task(ask_user(ctx, args, "call"))
        try:
            question = (await asyncio.wait_for(frames.get(), 5))["interactions"][0]
            sheet, account = question["parts"]
            assert [row["connection_id"] for row in account["account_choices"]] == ["goac_a", "goac_b", "goac_off"]
            body = {
                "workflow_copilot_chat_id": ctx.workflow_copilot_chat_id,
                "interaction_id": question["interaction_id"],
            }
            for refused in ("goac_off", "moac_x"):
                pick = {"answers": [{"part_id": account["part_id"], "choice_id": refused}]}
                assert (await client.post("/reply", json={**body, **pick})).status_code == 409
            answers = [
                {"part_id": sheet["part_id"], "text": "https://docs.example.test/d/1"},
                {"part_id": account["part_id"], "choice_id": "goac_a"},
            ]
            assert (await client.post("/reply", json={**body, "answers": answers})).status_code == 200
            result = await asyncio.wait_for(task, 5)
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        history = await client.get("/history", params={"workflow_copilot_chat_id": ctx.workflow_copilot_chat_id})
    assert result["parts"][1]["choice"]["connection_id"] == "goac_a"
    reason = {"active": None, "revoked": "account_not_active"}.get(read_at_pick, "accounts_unreadable")
    unapproved = None if reason is None else [{"connection_id": "goac_a", "reason": reason}]
    assert result.get("accounts_not_approved") == unapproved
    reloaded = QuestionInteraction.model_validate(history.json()["question_interactions"][0])
    assert reloaded.parts[1].model_dump(include={"account_choices"}) == {"account_choices": account["account_choices"]}
    assert reloaded.tool_result()["parts"] == result["parts"]
    policy = ctx.request_policy
    message = policy.canonical_user_message
    assert "https://docs.example.test/d/1" in message  # nosemgrep: incomplete-url-substring-sanitization
    approved = ["goac_a"] if read_at_pick == "active" else []
    assert policy.turn_approved_connection_ids == approved
    assert policy.reads_only_connection_ids == ([] if approved else ["goac_a"])
    carried = record_approved_credentials_in_global_llm_context(ctx, "") or ""
    assert _prior_approved_connection_ids(carried) == set(approved)


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["cancel", "interrupted"])
async def test_stopped_owner_disables_saved_question_and_rejects_late_reply(sqlite_engine, monkeypatch, ending):
    repo, client, ctx, frames = await setup_question_chat(sqlite_engine, monkeypatch)
    polled = asyncio.Event()
    if ending == "interrupted":
        poll = repo.poll_ember_question

        async def poll_then_wait(*args):
            result = await poll(*args)
            polled.set()
            # Cancel the actual owner after its real database session has closed,
            # rather than racing cancellation against SQLite's driver thread.
            await asyncio.Event().wait()
            return result

        monkeypatch.setattr(repo, "poll_ember_question", poll_then_wait)
    async with client:
        task = asyncio.create_task(
            ask_user(ctx, AskUserArguments.model_validate({"parts": [{"prompt": "Format?"}]}), "call")
        )
        try:
            frame = await asyncio.wait_for(frames.get(), 5)
            question = frame["interactions"][0]
            if ending == "cancel":
                response = await client.post(
                    "/cancel", json={"workflow_copilot_chat_id": ctx.workflow_copilot_chat_id, "cancel_token": "stop"}
                )
                assert response.status_code == 204
            else:
                await asyncio.wait_for(polled.wait(), 5)
                task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 5)
            history = await client.get("/history", params={"workflow_copilot_chat_id": ctx.workflow_copilot_chat_id})
            assert history.json()["question_interactions"][0]["status"] == (
                "cancelled" if ending == "cancel" else "interrupted"
            )
            late = await client.post(
                "/reply",
                json={
                    "workflow_copilot_chat_id": ctx.workflow_copilot_chat_id,
                    "interaction_id": question["interaction_id"],
                    "text": "CSV",
                },
            )
            assert late.status_code == 409
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "first,second", [("question", "question"), ("question", "credential"), ("credential", "question")]
)
async def test_overlapping_human_waits_pause_deadline_once(monkeypatch, first, second):
    now = [10.0]
    monkeypatch.setattr("skyvern.forge.sdk.ember.human_input_wait.time.monotonic", lambda: now[0])

    class Deadline:
        value = 100.0

        def when(self):
            return self.value

        def reschedule(self, value):
            self.value = value

        def expired(self):
            return False

    ctx = SimpleNamespace(
        human_input_wait=HumanInputWait(),
        model_stream_deadline=Deadline(),
        ember_question_pause_seconds=0,
        ember_credential_pause_seconds=0,
    )
    with pause_human_input(ctx, first):
        assert ctx.model_stream_deadline.when() is None
        now[0] = 20
        with pause_human_input(ctx, second):
            now[0] = 80
        assert ctx.model_stream_deadline.when() is None
        now[0] = 1000
    assert ctx.ember_question_pause_seconds + ctx.ember_credential_pause_seconds == 990
    assert ctx.model_stream_deadline.when() == 1090


@pytest.mark.asyncio
async def test_registered_tool_returns_both_observations_in_next_model_input_and_saved_history(
    sqlite_engine, monkeypatch
):
    from agents import Agent, Model, ModelResponse, RunConfig, Runner, Usage
    from openai.types.responses import ResponseFunctionToolCall, ResponseOutputMessage, ResponseOutputText

    from skyvern.forge.sdk.ember.tools import ask_user_tool
    from skyvern.forge.sdk.routes.ember import _persist_turn_messages
    from skyvern.forge.sdk.schemas.ember import EmberChatSender

    repo, client, ctx, frames = await setup_question_chat(sqlite_engine, monkeypatch)
    inputs = []
    arguments = {
        "parts": [
            {"prompt": "Delivery?", "choices": ["Email", "Download"]},
            {
                "prompt": "Where should I order from?",
                "choices": [
                    "Use the saved restaurant",
                    {"text": "Choose another restaurant", "detail_prompt": "Which restaurant?"},
                ],
            },
        ]
    }

    class FixtureModel(Model):
        async def get_response(self, *args, **kwargs):
            inputs.append(kwargs["input"] if "input" in kwargs else args[1])
            if len(inputs) == 1:
                output = [
                    ResponseFunctionToolCall(
                        type="function_call",
                        call_id="fixture-call",
                        name="ask_user",
                        arguments=json.dumps(arguments),
                        id="fc_fixture",
                    )
                ]
            else:
                output = [
                    ResponseOutputMessage(
                        type="message",
                        id="message",
                        role="assistant",
                        status="completed",
                        content=[ResponseOutputText(type="output_text", text="Response received", annotations=[])],
                    )
                ]
            return ModelResponse(output=output, usage=Usage(), response_id=f"response-{len(inputs)}")

        async def stream_response(self, *args, **kwargs):
            raise AssertionError("This fixture uses the SDK's ordinary runner")
            yield

    guidance = "Keep questions and choice labels concise. Aim for 200 characters or fewer per question or choice, and offer no more than eight choices."
    assert guidance in ask_user_tool.description
    async with client:
        execution = asyncio.create_task(
            Runner.run(
                Agent(name="Fixture", model=FixtureModel(), tools=[ask_user_tool]),
                "Ask for delivery",
                context=ctx,
                run_config=RunConfig(tracing_disabled=True),
            )
        )
        try:
            frame = await asyncio.wait_for(frames.get(), 5)
            question = frame["interactions"][0]
            part, restaurant = question["parts"]
            another = restaurant["choices"][1]
            assert another["detail_prompt"] == "Which restaurant?"
            body = {
                "workflow_copilot_chat_id": ctx.workflow_copilot_chat_id,
                "interaction_id": question["interaction_id"],
                "answers": [
                    {"part_id": part["part_id"], "choice_id": part["choices"][0]["choice_id"]},
                    {
                        "part_id": restaurant["part_id"],
                        "choice_id": another["choice_id"],
                        "text": "The corner pizzeria",
                    },
                ],
                "text": "Do not email it.\nLet me download it instead.",
            }
            accepted = await client.post("/reply", json=body)
            assert accepted.status_code == 200, accepted.text
            await asyncio.wait_for(execution, 5)
            outputs = [item for item in inputs[1] if item.get("type") == "function_call_output"]
            assert len(outputs) == 1
            assert outputs[0]["call_id"] == "fixture-call"
            result = json.loads(outputs[0]["output"])
            assert result["parts"][0]["choice"]["text"] == "Email"
            # The model sees the option the user picked together with the detail they typed for it.
            assert result["parts"][1]["choice"] == another
            assert result["parts"][1]["text"] == "The corner pizzeria"
            assert result["text"] == body["text"]
            chat = await repo.get_ember_chat_by_id("org", ctx.workflow_copilot_chat_id)
            await _persist_turn_messages(
                chat=chat,
                turn_id="turn",
                user_message="Ask for delivery",
                audio_artifact_id=None,
                user_row_already_persisted=True,
                sender=EmberChatSender.USER,
                assistant_content="Response received",
                global_llm_context=None,
                turn_outcome=None,
                narrative_payload=None,
            )
            saved = await client.get("/history", params={"workflow_copilot_chat_id": ctx.workflow_copilot_chat_id})
            assert saved.json()["question_interactions"] == [accepted.json()]
            chat = await repo.get_ember_chat_by_id("org", ctx.workflow_copilot_chat_id)
            assert not chat.pending_turns
            duplicate = await client.post("/reply", json=body)
            assert duplicate.json() == accepted.json()
            assert len(inputs) == 2
        finally:
            if not execution.done():
                execution.cancel()
                await asyncio.gather(execution, return_exceptions=True)


@pytest.mark.asyncio
async def test_long_wait_reply_cannot_be_recovered_before_delivery_and_redaction_keeps_structure(
    sqlite_engine, monkeypatch
):
    from sqlalchemy import select

    from skyvern.forge.sdk.db.models import EmberChatModel
    from skyvern.forge.sdk.ember.agent import _format_chat_history
    from skyvern.forge.sdk.routes.ember import _persist_turn_messages
    from skyvern.forge.sdk.schemas.ember import EmberChatHistoryResponse, EmberChatSender

    repo, client, ctx, frames = await setup_question_chat(sqlite_engine, monkeypatch)
    # Prevent handler polling after its initial pending read until the HTTP/history checks finish.
    monkeypatch.setattr("skyvern.forge.sdk.ember.ask_user.QUESTION_POLL_SECONDS", 0.2)
    async with client:
        task = asyncio.create_task(
            ask_user(ctx, AskUserArguments.model_validate({"parts": [{"prompt": "Format?"}]}), "call")
        )
        try:
            question = (await asyncio.wait_for(frames.get(), 5))["interactions"][0]
            async with repo.Session() as session:
                model = (
                    await session.scalars(
                        select(EmberChatModel).where(EmberChatModel.ember_chat_id == ctx.workflow_copilot_chat_id)
                    )
                ).one()
                turn = EmberPendingTurn.model_validate(model.pending_turns["turn"])
                turn.started_at = datetime.now(UTC) - timedelta(days=90)
                model.pending_turns = {"turn": turn.model_dump(mode="json")}
                await session.commit()
            response = await client.post(
                "/reply",
                json={
                    "workflow_copilot_chat_id": ctx.workflow_copilot_chat_id,
                    "interaction_id": question["interaction_id"],
                    "text": "CSV; password: fixture-secret-value",
                },
            )
            assert response.status_code == 200, response.text
            assert "fixture-secret-value" not in response.text
            history = await client.get("/history", params={"workflow_copilot_chat_id": ctx.workflow_copilot_chat_id})
            assert history.json()["question_interactions"][0]["status"] == "resolved"
            assert (
                await repo.claim_pending_ember_turn(
                    "org", ctx.workflow_copilot_chat_id, "turn", datetime.now(UTC) - timedelta(minutes=5)
                )
                == "refused"
            )
            result = await asyncio.wait_for(task, 5)
            assert result["text"].startswith("CSV;")
            chat = await repo.get_ember_chat_by_id("org", ctx.workflow_copilot_chat_id)
            await _persist_turn_messages(
                chat=chat,
                turn_id="turn",
                user_message="Format?",
                audio_artifact_id=None,
                user_row_already_persisted=True,
                sender=EmberChatSender.USER,
                assistant_content="Ready.",
                global_llm_context=None,
                turn_outcome=None,
                narrative_payload=None,
            )
            history = await client.get("/history", params={"workflow_copilot_chat_id": ctx.workflow_copilot_chat_id})
            loaded = EmberChatHistoryResponse.model_validate(history.json())
            model_history = _format_chat_history(loaded.chat_history)
            assert "CSV;" in model_history
            assert "fixture-secret-value" not in model_history
            assert "user question result:" in model_history
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_abrupt_owner_loss_rejects_reply_and_disables_saved_card(sqlite_engine, monkeypatch):
    from sqlalchemy import select

    from skyvern.forge.sdk.db.models import EmberChatModel

    repo, client, ctx, _ = await setup_question_chat(sqlite_engine, monkeypatch)
    # Persisted fixture represents a killed worker: no handler/finally can run.
    question = create_question_interaction(
        AskUserArguments.model_validate({"parts": [{"prompt": "Format?"}]}), turn_id="turn", tool_call_id="lost-call"
    )
    await repo.start_ember_question("org", ctx.workflow_copilot_chat_id, question)
    async with repo.Session() as session:
        model = (
            await session.scalars(
                select(EmberChatModel).where(EmberChatModel.ember_chat_id == ctx.workflow_copilot_chat_id)
            )
        ).one()
        turn = EmberPendingTurn.model_validate(model.pending_turns["turn"])
        turn.question_heartbeat_at = datetime.now(UTC) - timedelta(minutes=1)
        model.pending_turns = {"turn": turn.model_dump(mode="json")}
        await session.commit()
    async with client:
        history = await client.get("/history", params={"workflow_copilot_chat_id": ctx.workflow_copilot_chat_id})
        assert history.json()["question_interactions"][0]["status"] == "interrupted"
        assert history.json()["pending_question_cancel_token"] is None
        late = await client.post(
            "/reply",
            json={
                "workflow_copilot_chat_id": ctx.workflow_copilot_chat_id,
                "interaction_id": question.interaction_id,
                "text": "CSV",
            },
        )
        assert late.status_code == 409


@pytest.mark.asyncio
async def test_invalid_and_duplicate_replies_do_not_call_secret_provider(sqlite_engine, monkeypatch):
    from skyvern.forge.sdk.routes import ember as routes

    repo, client, ctx, _ = await setup_question_chat(sqlite_engine, monkeypatch)
    question = create_question_interaction(
        AskUserArguments.model_validate({"parts": [{"prompt": "Format?", "choices": ["CSV"]}]}),
        turn_id="turn",
        tool_call_id="call",
    )
    await repo.start_ember_question("org", ctx.workflow_copilot_chat_id, question)
    resolver = routes.resolve_raw_secret_safety_handler
    body = {"workflow_copilot_chat_id": ctx.workflow_copilot_chat_id, "interaction_id": question.interaction_id}
    answer = {"part_id": question.parts[0].part_id, "text": "CSV"}
    async with client:
        for submission, status in [
            ({**body, "interaction_id": "unknown", "answers": [answer] * 100}, 404),
            ({**body, "answers": [answer, answer]}, 409),
            ({**body, "answers": [{"part_id": "foreign", "text": "CSV"}]}, 409),
            ({**body, "answers": [{**answer, "choice_id": "foreign"}]}, 409),
        ]:
            result = await client.post("/reply", json=submission)
            assert result.status_code == status
            resolver.assert_not_awaited()
        accepted = await client.post("/reply", json={**body, "text": "CSV"})
        assert accepted.status_code == 200
        resolver.reset_mock()
        duplicate = await client.post("/reply", json={**body, "answers": [answer] * 100})
        assert duplicate.json() == accepted.json()
        resolver.assert_not_awaited()


@pytest.mark.asyncio
async def test_question_reply_persists_raw_secret_detection(sqlite_engine, monkeypatch):
    from skyvern.forge.sdk.routes import ember as routes

    sentinel = "Sentinel-Pass-7Q2"
    repo, client, ctx, frames = await setup_question_chat(sqlite_engine, monkeypatch)
    monkeypatch.setattr(app, "CACHE", LocalCache())
    ctx.request_policy = RequestPolicy()
    monkeypatch.setattr(
        routes,
        "screen_raw_secret_safety",
        AsyncMock(
            return_value=_RawSecretSafetyScreen(
                status="detected",
                canonical_user_message="https://portal.example.com/login [REDACTED]",
            )
        ),
    )

    async with client:
        task = asyncio.create_task(
            ask_user(
                ctx,
                AskUserArguments.model_validate({"parts": [{"prompt": "Sign-in URL?"}]}),
                "call",
            )
        )
        question = (await asyncio.wait_for(frames.get(), 5))["interactions"][0]
        result = await client.post(
            "/reply",
            json={
                "workflow_copilot_chat_id": ctx.workflow_copilot_chat_id,
                "interaction_id": question["interaction_id"],
                "text": f"https://portal.example.com/login password={sentinel}",
            },
        )
        tool_result = await asyncio.wait_for(task, 5)
        steer = await client.post(
            "/steer",
            json={
                "workflow_copilot_chat_id": ctx.workflow_copilot_chat_id,
                "cancel_token": "stop",
                "steer_id": "steer_1",
                "message": f"also {sentinel}",
            },
        )
        history = await client.get("/history", params={"workflow_copilot_chat_id": ctx.workflow_copilot_chat_id})
    resolved_frame = await frames.get()
    stored = await repo.get_ember_chat_by_id("org", ctx.workflow_copilot_chat_id)

    assert result.status_code == 200
    assert result.json()["response"] == {
        "answers": [],
        "text": "https://portal.example.com/login [REDACTED]",
        "skipped": False,
        "raw_secret_detected": True,
    }
    assert ctx.request_policy.raw_secret_redacted_draft is True
    assert ctx.request_policy.testing_intent != "skip_test"
    assert ctx.request_policy.allow_run_blocks is True
    egress = {
        "reply": result.text,
        "steer": steer.text,
        "history": history.text,
        "resolved_frame": json.dumps(resolved_frame),
        "tool_result": json.dumps(tool_result),
        "stored_pending_turn": stored.pending_turns["turn"].model_dump_json(),
    }
    for surface, text in egress.items():
        assert sentinel not in text, surface


@pytest.mark.asyncio
async def test_client_checkins_extend_wait_and_abandoned_handler_exits(sqlite_engine, monkeypatch):
    from skyvern.forge.sdk.db.repositories import workflow_parameters as records

    repo, client, ctx, frames = await setup_question_chat(sqlite_engine, monkeypatch)
    now = [datetime.now(UTC)]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now[0]

    monkeypatch.setattr(records, "datetime", Clock)
    async with client:
        task = asyncio.create_task(
            ask_user(ctx, AskUserArguments.model_validate({"parts": [{"prompt": "Format?"}]}), "call")
        )
        try:
            question = (await asyncio.wait_for(frames.get(), 5))["interactions"][0]
            for _ in range(3):
                now[0] += timedelta(minutes=4)
                # Authenticated history polling, including after a temporary disconnect,
                # keeps the recipient present without spending execution time.
                await repo.poll_ember_question("org", ctx.workflow_copilot_chat_id, question["interaction_id"])
                history = await client.get(
                    "/history", params={"workflow_copilot_chat_id": ctx.workflow_copilot_chat_id}
                )
                assert history.json()["question_interactions"][0]["status"] == "pending"
                assert not task.done()
            now[0] += timedelta(minutes=6)
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 5)
            history = await client.get("/history", params={"workflow_copilot_chat_id": ctx.workflow_copilot_chat_id})
            assert history.json()["question_interactions"][0]["status"] == "interrupted"
            late = await client.post(
                "/reply",
                json={
                    "workflow_copilot_chat_id": ctx.workflow_copilot_chat_id,
                    "interaction_id": question["interaction_id"],
                    "text": "CSV",
                },
            )
            assert late.status_code == 409
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("silent_minutes, still_open", [(6, True), (30, False)])
async def test_detached_question_stays_open_thirty_minutes_without_reads(
    sqlite_engine, monkeypatch, silent_minutes, still_open
):
    repo, client, ctx, frames = await setup_question_chat(
        sqlite_engine, monkeypatch, int(DETACHED_QUESTION_CLIENT_GRACE.total_seconds())
    )
    now = [datetime.now(UTC)]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now[0]

    monkeypatch.setattr(repositories.workflow_parameters, "datetime", Clock)
    async with client:
        task = asyncio.create_task(
            ask_user(ctx, AskUserArguments.model_validate({"parts": [{"prompt": "Format?"}]}), "call")
        )
        try:
            question = (await asyncio.wait_for(frames.get(), 5))["interactions"][0]
            now[0] += timedelta(minutes=silent_minutes)
            await asyncio.sleep(0.1)
            if still_open:
                assert not task.done()
                history = (
                    await client.get("/history", params={"workflow_copilot_chat_id": ctx.workflow_copilot_chat_id})
                ).json()
                assert history["question_interactions"][0]["status"] == "pending"
                assert datetime.fromisoformat(history["in_flight_turn"]["question_open_until"]) == (
                    now[0] + DETACHED_QUESTION_CLIENT_GRACE
                )
            else:
                with pytest.raises(asyncio.CancelledError):
                    await asyncio.wait_for(task, 5)
            reply = await client.post(
                "/reply",
                json={
                    "workflow_copilot_chat_id": ctx.workflow_copilot_chat_id,
                    "interaction_id": question["interaction_id"],
                    "text": "CSV",
                },
            )
            if still_open:
                assert reply.status_code == 200
                assert (await asyncio.wait_for(task, 5))["text"] == "CSV"
            else:
                assert reply.status_code == 409
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("grace_seconds", [None, int(DETACHED_QUESTION_CLIENT_GRACE.total_seconds())])
async def test_question_open_until_is_the_expiry_deadline_for_the_starter_only(
    sqlite_engine, monkeypatch, grace_seconds
):
    repo, client, ctx, _ = await setup_question_chat(sqlite_engine, monkeypatch, grace_seconds)
    params = {"workflow_copilot_chat_id": ctx.workflow_copilot_chat_id}
    async with client:
        before_question = (await client.get("/history", params=params)).json()
        question = create_question_interaction(
            AskUserArguments.model_validate({"parts": [{"prompt": "Format?"}]}), turn_id="turn", tool_call_id="call"
        )
        await repo.start_ember_question("org", ctx.workflow_copilot_chat_id, question)
        open_until = datetime.fromisoformat(
            (await client.get("/history", params=params)).json()["in_flight_turn"]["question_open_until"]
        )
        stored = (await repo.get_ember_chat_by_id("org", ctx.workflow_copilot_chat_id)).pending_turns["turn"]
        monkeypatch.setattr(app.AGENT_FUNCTION, "ember_turn_control_allowed", AsyncMock(return_value=False))
        not_starter = (await client.get("/history", params=params)).json()

    assert before_question["in_flight_turn"]["question_open_until"] is None
    grace = QUESTION_CLIENT_GRACE if grace_seconds is None else DETACHED_QUESTION_CLIENT_GRACE
    assert open_until == stored.question_client_seen_at + grace
    assert open_until == stored.question_client_deadline(stored.question_interactions[0])
    assert not_starter["in_flight_turn"]["question_open_until"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_during_screen", [False, True])
async def test_near_expiry_reply_renews_client_presence_and_rechecks_cancel(
    sqlite_engine, monkeypatch, cancel_during_screen
):
    from skyvern.forge.sdk.db.repositories import workflow_parameters as records
    from skyvern.forge.sdk.routes import ember as routes

    repo, client, ctx, _ = await setup_question_chat(sqlite_engine, monkeypatch)
    now = [datetime.now(UTC)]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now[0]

    monkeypatch.setattr(records, "datetime", Clock)
    question = create_question_interaction(
        AskUserArguments.model_validate({"parts": [{"prompt": "Format?"}]}), turn_id="turn", tool_call_id="call"
    )
    await repo.start_ember_question("org", ctx.workflow_copilot_chat_id, question)
    now[0] += timedelta(minutes=4, seconds=59)
    await repo.poll_ember_question("org", ctx.workflow_copilot_chat_id, question.interaction_id)

    async def screen(text, handler, **kwargs):
        now[0] += timedelta(minutes=2)
        if cancel_during_screen:
            await repo.cancel_ember_questions("org", ctx.workflow_copilot_chat_id, "stop")
        # Simulate the actual owner polling while the provider is processing.
        recorded = await repo.poll_ember_question("org", ctx.workflow_copilot_chat_id, question.interaction_id)
        assert recorded.status == ("cancelled" if cancel_during_screen else "pending")
        return _RawSecretSafetyScreen(status="clean", canonical_user_message=text)

    monkeypatch.setattr(routes, "screen_raw_secret_safety", screen)
    async with client:
        result = await client.post(
            "/reply",
            json={
                "workflow_copilot_chat_id": ctx.workflow_copilot_chat_id,
                "interaction_id": question.interaction_id,
                "text": "CSV",
            },
        )
        assert result.status_code == (409 if cancel_during_screen else 200)
        recorded = await repo.poll_ember_question("org", ctx.workflow_copilot_chat_id, question.interaction_id)
        assert recorded.status == ("cancelled" if cancel_during_screen else "resolved")


@pytest.mark.asyncio
@pytest.mark.parametrize("delayed", [False, True])
async def test_cleanup_failure_cannot_trap_cancelled_question_owner(sqlite_engine, monkeypatch, delayed):
    import importlib

    questions = importlib.import_module("skyvern.forge.sdk.ember.ask_user")
    repo, client, ctx, frames = await setup_question_chat(sqlite_engine, monkeypatch)
    release = asyncio.Event()
    cleanup_started = asyncio.Event()
    cleanup_tasks = []

    async def failed_cleanup(*args):
        cleanup_tasks.append(asyncio.current_task())
        cleanup_started.set()
        if delayed:
            try:
                await release.wait()
            except asyncio.CancelledError:
                # A driver may need time to unwind after cancellation.
                await release.wait()
        raise RuntimeError("fixture cleanup failure")

    monkeypatch.setattr(repo, "interrupt_ember_question", failed_cleanup)
    monkeypatch.setattr(questions, "QUESTION_CLEANUP_TIMEOUT_SECONDS", 0.01, raising=False)
    async with client:
        task = asyncio.create_task(
            ask_user(ctx, AskUserArguments.model_validate({"parts": [{"prompt": "Format?"}]}), "call")
        )
        try:
            await asyncio.wait_for(frames.get(), 5)
            await repo.cancel_ember_questions("org", ctx.workflow_copilot_chat_id, "stop")
            await asyncio.wait_for(cleanup_started.wait(), 5)
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 1)
            if delayed:
                assert not cleanup_tasks[0].done()
                assert cleanup_tasks[0] in questions._PENDING_QUESTION_CLEANUPS
        finally:
            release.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, *cleanup_tasks, return_exceptions=True)
        assert all(item not in questions._PENDING_QUESTION_CLEANUPS for item in cleanup_tasks)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case, statuses, copied",
    [
        ("saved", [200, 409], True),
        ("refused", [200, 409], False),
        ("crashed", [200, 409], None),
        ("changed", [409, 409], False),
        ("deleted", [403, 403], False),
    ],
)
async def test_an_approved_copy_is_saved_once_and_its_result_recorded(
    sqlite_engine_factory, monkeypatch, case, statuses, copied
):
    """Catches a card that copies twice, copies a version it did not show, or reports a copy that was not saved."""
    _, client, ctx, frames = await setup_question_chat(sqlite_engine_factory(), monkeypatch)
    client._transport.app.add_api_route("/copy", ember_routes.ember_workflow_copy, methods=["POST"])
    client._transport.app.dependency_overrides[ember_routes.org_auth_service.get_current_user_id_or_none] = lambda: None
    workflows = WorkflowsRepository(BaseAlchemyDB(sqlite_engine_factory()).Session)
    monkeypatch.setattr(app.DATABASE, "workflows", workflows)
    principal = RequestPrincipal("org", AuthKind.bearer, "user", "org:admin")
    monkeypatch.setattr(workflow_copy, "get_request_principal", lambda: principal)
    monkeypatch.setattr(ember_routes, "get_request_principal", lambda: principal)
    empty = {"parameters": [], "blocks": []}
    saved_ids = []

    async def save(**_):
        if case == "refused":
            raise HTTPException(status_code=422, detail="Unknown block type")
        if case == "crashed":
            raise RuntimeError("connection reset")
        saved_ids.append((await workflows.create_workflow("Copy", empty, organization_id="org")).workflow_permanent_id)
        return SimpleNamespace(workflow_permanent_id=saved_ids[-1])

    monkeypatch.setattr(ember_routes, "create_workflow", save)
    source = await workflows.create_workflow("Invoices", empty, organization_id="org")
    call = asyncio.create_task(
        workflow_copy.copy_saved_workflow(ctx, tool_call_id="call", workflow_permanent_id=source.workflow_permanent_id)
    )
    card = (await asyncio.wait_for(frames.get(), 5))["interactions"][0]
    if case == "changed":
        await workflows.update_workflow(source.workflow_id, organization_id="org", title="Receipts")
    elif case == "deleted":
        await workflows.soft_delete_workflow_by_id(source.workflow_id, "org")
    reply = {"ember_chat_id": ctx.workflow_copilot_chat_id, "interaction_id": card["interaction_id"]}

    approvals = [client.post("/copy", json={**reply, "yaml_definition": "title: Copy"}) for _ in range(2)]
    assert sorted(response.status_code for response in await asyncio.gather(*approvals)) == statuses
    if 200 not in statuses:
        assert not call.done()
        assert (await client.post("/reply", json={**reply, "skipped": True})).status_code == 200
    result = await asyncio.wait_for(call, 5)
    assert (result["copied"], result.get("failure")) == (copied, "Unknown block type" if case == "refused" else None)
    assert [result["copy_workflow_permanent_id"]] == (saved_ids or [None])
    await client.aclose()


def test_question_records_do_not_exempt_dead_turns_from_retention():
    from skyvern.forge.sdk.db.repositories.workflow_parameters import _prune_pending_turns

    now = datetime.now(UTC)
    old = now - timedelta(days=90)
    question = create_question_interaction(
        AskUserArguments.model_validate({"parts": [{"prompt": "Format?"}]}), turn_id="turn", tool_call_id="call"
    )
    entry = EmberPendingTurn(
        turn_id="turn",
        started_at=old,
        question_interactions=[question],
        question_heartbeat_at=now,
        question_client_seen_at=now,
    )
    live = entry.model_dump(mode="json")
    dead = {**live, "question_heartbeat_at": old.isoformat()}
    absent = {**live, "question_client_seen_at": old.isoformat()}
    resolved = entry.model_copy(deep=True)
    resolved.question_interactions[0].status = "resolved"
    resolved.question_interactions[0].resolved_at = now
    recent = resolved.model_dump(mode="json")
    resolved.question_interactions[0].resolved_at = old
    expired = resolved.model_dump(mode="json")
    [dead_question] = dead["question_interactions"]
    review = {"rows": [], "total_credential_count": 0, "claimed_at": now.isoformat()}
    claimed = {**dead, "question_interactions": [{**dead_question, "credential_delete_review": review}]}
    assert _prune_pending_turns(
        {"live": live, "dead": dead, "absent": absent, "recent": recent, "expired": expired, "claimed": claimed}
    ) == {"live": live, "recent": recent, "claimed": claimed}

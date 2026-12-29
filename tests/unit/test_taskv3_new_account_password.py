"""A password that a run makes: typed by placeholder, and read by the customer in the output only."""

from __future__ import annotations

import json
import string
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncEngine

from skyvern.forge import app
from skyvern.forge.agent import ForgeAgent
from skyvern.forge.sdk.api.llm.api_handler_factory import _redact_message_text_content, _redact_prompt_text
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.core.skyvern_context import SkyvernContext
from skyvern.forge.sdk.db.agent_db import AgentDB
from skyvern.forge.sdk.db.models import ActionModel
from skyvern.forge.sdk.models import StepStatus
from skyvern.forge.sdk.workflow.context_manager import WorkflowContextManager
from skyvern.forge.sdk.workflow.models.block import TaskBlock
from skyvern.forge.sdk.workflow.models.pdf_fill_block import PdfFillBlock
from skyvern.forge.taskv3.engine import run_task_v3_agent_loop
from skyvern.forge.taskv3.loop import LoopOutcome
from skyvern.forge.taskv3.new_account_password import (
    NEW_ACCOUNT_PASSWORD_TOOL,
    with_new_account_password,
    with_password_record,
)
from skyvern.utils.run_data_scrub import scrub_block_output
from skyvern.webeye.actions.actions import ActionType, InputTextAction
from skyvern.webeye.typed_logins import begin_block
from tests.unit.conftest import make_block_output_parameter
from tests.unit.helpers import make_organization
from tests.unit.test_agent_task_v3 import _run_execute_task_v3
from tests.unit.test_taskv3_loop import _ScriptedCaller
from tests.unit.test_taskv3_tools import _fixed_page_provider, _MaskRecordingPage

_PLACEHOLDER = "new_account_password_cafe0001"
_PASSWORD = "Rk7!tq2Wz%m9Lx4c"
_NEW = {"account": "new", "task_on_accounts": "", "task_on_passwords": "", "task_says": "nothing"}


class _Caller(_ScriptedCaller):
    """Sends the run's own placeholder where the script says _PLACEHOLDER."""

    offers_as_expected = True

    async def call(self, **kwargs: Any) -> dict[str, Any]:
        passwords = skyvern_context.ensure_context().new_account_passwords
        for placeholder in passwords:
            self._script = json.loads(json.dumps(self._script).replace(_PLACEHOLDER, placeholder))
        self.offers_as_expected &= ("generated_password" in json.dumps(kwargs["tools"])) == bool(passwords)
        return await super().call(**kwargs)


class _FormPage(_MaskRecordingPage):
    """Its fields also tell which document they belong to."""

    def locator(self, selector: str) -> SimpleNamespace:
        found = super().locator(selector)
        other_site = SimpleNamespace(url="https://example.org/widget", parent_frame=self)
        empty_frame_there = SimpleNamespace(url="about:blank", parent_frame=other_site)
        frame = empty_frame_there if selector == "#widget" else self
        handle = SimpleNamespace(owner_frame=AsyncMock(return_value=frame))
        found.first.element_handle = AsyncMock(return_value=handle)
        return found


async def _run(
    context: SkyvernContext, script: list[Any], failed_writes: int = 0, **run: Any
) -> tuple[LoopOutcome, list[tuple[str, str | None]]]:
    """The outcome, and in their order the texts that were typed, the passwords that were handed over, and the fields
    that were covered on screen."""
    page = _FormPage()

    async def hand_over(password: str) -> None:
        nonlocal failed_writes
        if failed_writes:
            failed_writes -= 1
            raise OSError("the database does not answer")
        page.calls.append(("handed over", {"text": password}))

    caller = _Caller(script)
    skyvern_context.set(context)
    try:
        outcome = await run_task_v3_agent_loop(
            page_provider=_fixed_page_provider(page),
            llm_caller=caller,
            starting_url="https://example.test/",
            on_new_account_password=hand_over,
            **run,
        )
    finally:
        skyvern_context.reset()
    assert caller.offers_as_expected, "`type` has its input for a generated password from the first one on"
    seen = {"fill": "typed", "type": "typed", "handed over": "handed over", "mask": "covered"}
    return outcome, [(seen[name], call.get("text")) for name, call in page.calls if name in seen]


@pytest.mark.asyncio
@pytest.mark.usefixtures("public_dns")
@pytest.mark.parametrize(
    ("failed_writes", "asked_again", "order"),
    [
        (0, 0, ["handed over", "covered", "typed", "covered", "typed"]),
        (1, 0, ["handed over", "covered", "typed"]),
        (0, 2, ["handed over", *["covered", "typed"] * 4]),
    ],
)
async def test_only_the_page_and_the_output_get_the_password(
    failed_writes: int, asked_again: int, order: list[str]
) -> None:
    """The model reads the password of a new account in plain text, or types it on another site's page."""
    context = SkyvernContext(task_id="tsk_sign_up")
    begin_block(context, "tsk_sign_up", "task", "https://example.test/")
    finish = {
        "status": "completed",
        "reason": f"signed up with {_PLACEHOLDER}",
        "extracted_output": {"password": _PLACEHOLDER},
    }
    outcome, texts = await _run(
        context,
        [
            [(NEW_ACCOUNT_PASSWORD_TOOL, {**_NEW, "length": 10, "symbols": "&_"})],
            [("type", {"selector": "#password", "generated_password": _PLACEHOLDER})],
            [("type", {"selector": "#repeat", "generated_password": _PLACEHOLDER[:-1]})],
            [("type", {"selector": "#repeat", "generated_password": _PLACEHOLDER})],
            [("type", {"selector": "#note", "text": _PLACEHOLDER[:-1]})],
            *[
                [("click", {"selector": "#submit"})],
                [("type", {"selector": "#password", "text": _PLACEHOLDER})],
            ]
            * asked_again,
            [("type", {"selector": "#widget", "text": _PLACEHOLDER})],
            [("navigate", {"url": "https://example.org/"})],
            [("type", {"selector": "#password", "generated_password": _PLACEHOLDER})],
            [("finish", finish)],
        ],
        failed_writes=failed_writes,
        goal="Create an account and return its login.",
    )

    ((placeholder, password),) = context.new_account_passwords.items()
    # Ordinary text goes in twice: without its last character, then whole.
    as_written = [text for _, text in texts if text and text.startswith(_PLACEHOLDER[:-2])]
    assert as_written[-1] == _PLACEHOLDER[:-1]
    texts = [(event, text) for event, text in texts if text not in as_written]
    assert texts == [(event, None if event == "covered" else password) for event in order]
    assert len(password) == 10 and set(password) & set(string.punctuation) == {"_"}
    assert outcome.extracted_output == {"password": password}
    assert password not in outcome.reason + json.dumps(outcome.messages)
    refusal = "was first typed on https://example.test, and this field is on https://example.org."
    assert json.dumps(outcome.messages).count(refusal) == 2
    incomplete = f"takes only the whole placeholder of a password that this run made ({placeholder})."
    assert json.dumps(outcome.messages).count(incomplete) == 1
    assert placeholder not in outcome.reason and "new_account_password in the run's output" in outcome.reason
    assert password in context.runtime_secret_values


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("address", "typed"),
    [("https://example.test/", [("covered", None), ("typed", _PASSWORD)]), ("{{ sign_up_output.link }}", [])],
)
async def test_a_later_block_types_the_password_that_its_model_never_sees(
    monkeypatch: pytest.MonkeyPatch,
    sqlite_engine: AsyncEngine,
    address: str,
    typed: list[tuple[str, str | None]],
) -> None:
    """A run that starts with an earlier run's outputs shows its model the password that v3 made there, or a block
    types the password on another site because a page chose the block's address."""
    context = SkyvernContext(task_id="tsk_later", workflow_run_id="wr_later")
    monkeypatch.setattr(app, "WORKFLOW_CONTEXT_MANAGER", WorkflowContextManager())
    sign_in = TaskBlock(label="sign_in", url=address, output_parameter=make_block_output_parameter("sign_in_output"))
    status = {"new_account_password": "pending_approval", "generated_passwords": {"account": "pending_approval"}}
    with skyvern_context.scoped(context):
        await app.WORKFLOW_CONTEXT_MANAGER.initialize_workflow_run_context(
            make_organization(datetime.now(UTC)),
            *("wr_later", "synthetic", "w_later", "wpid_later"),
            *([], [], [], []),
            block_outputs={
                "sign_up": with_password_record({"extracted_information": None}, [_PASSWORD]),
                "check": {"extracted_information": status},
                "text_prompt": {**status, "extracted_information": status},
            },
            workflow=SimpleNamespace(workflow_definition=SimpleNamespace(blocks=[sign_in], parameters=[])),
        )
    ((placeholder, password),) = context.new_account_passwords.items()
    assert password == _PASSWORD
    context.new_account_password_sites[placeholder] = "https://example.org"
    site = "https://example.test/"
    begin_block(context, "tsk_later", "task", site, given_url=site, label="sign_in")
    outcome, texts = await _run(
        context,
        [
            [("type", {"selector": "#password", "text": _PLACEHOLDER})],
            [("finish", {"status": "completed", "reason": "signed in"})],
        ],
        goal=f"Sign in with the password {placeholder}.",
    )
    assert outcome.status == "completed"
    assert texts == typed

    database = AgentDB("sqlite+aiosqlite://", db_engine=sqlite_engine)
    await database.organizations.create_organization("synthetic", organization_id="o_password")
    goal, payload = f"Sign in with the password {_PASSWORD}.", {"login": {"password": _PASSWORD}}
    with skyvern_context.scoped(context):
        task = await database.tasks.create_task(
            "https://example.test/",
            None,
            goal,
            None,
            payload,
            organization_id="o_password",
            error_code_mapping={"refused": goal},
        )
        prompt = _redact_prompt_text(goal, set())
        messages = _redact_message_text_content([{"role": "user", "content": goal}], set())
        field = {"attributes": {"value": _PASSWORD}}
        action = InputTextAction(
            **{"task_id": task.task_id, "step_id": "stp_later", "step_order": 0, "action_order": 0},
            **{"element_id": "password", "text": _PASSWORD, "intention": goal, "skyvern_element_data": field},
        )
        await database.workflow_params.create_action(action)
        async with database.Session() as session:
            row = (await session.scalars(select(ActionModel))).one()
        step = json.dumps([row.action_json, row.intention, row.skyvern_element_data], default=str)
        address = context.hide_from_model(f"POST example.test/welcome/{_PASSWORD}")
        repeated = with_password_record({"extracted_information": [f"sam / {_PASSWORD}"]})
    assert list(repeated["generated_passwords"].values()) == [_PASSWORD]
    assert (task.navigation_goal, task.navigation_payload) == (
        f"Sign in with the password {placeholder}.",
        {"login": {"password": placeholder}},
    )
    assert task.error_code_mapping == {"refused": task.navigation_goal}
    assert prompt == task.navigation_goal
    assert messages == [{"role": "user", "content": task.navigation_goal}]
    assert _PASSWORD not in step and placeholder not in step and "made by Skyvern" in step
    assert address == f"POST example.test/welcome/{placeholder}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "workflow_rules", "first_result", "made"),
    [
        ({"account": "existing"}, "Never guess a password.", "only for a new account", 0),
        ({"task_says": "only_given"}, "", "the task forbids", 0),
        ({"task_says": "no"}, "", "none of its values", 0),
        ({"length": 4}, "", "length must be", 0),
        ({"symbols": "€"}, "", "symbols must hold", 0),
        ({}, "Never guess a password.", "Never guess a password.", 1),
        ({"task_says": "never_invent"}, "Never guess a password.", "Never guess a password.", 0),
    ],
)
async def test_no_password_is_made(answer: dict[str, Any], workflow_rules: str, first_result: str, made: int) -> None:
    """The run makes up a password for an account that already exists, or against a ban in the workflow's own system
    prompt: the model called twice in one turn and never read it."""
    context = SkyvernContext()
    call = (NEW_ACCOUNT_PASSWORD_TOOL, {**_NEW, **answer})
    outcome, _ = await _run(
        context,
        [[call, call], [call], [("finish", {"status": "completed", "reason": "asked for a password"})]],
        goal="Create an account.",
        goal_instructions=workflow_rules,
    )
    first = next(message["content"] for message in outcome.messages if message["role"] == "tool")
    assert first_result in first
    assert len(context.new_account_passwords) == made


@pytest.mark.parametrize(
    ("output", "typed", "expected"),
    [
        (None, [_PASSWORD], {"new_account_password": _PASSWORD}),
        (
            {"login": f"sam / {_PASSWORD}"},
            [_PASSWORD],
            {"login": f"sam / {_PASSWORD}", "new_account_password": _PASSWORD},
        ),
        (["sam", _PASSWORD], [_PASSWORD], {"output": ["sam", _PASSWORD], "new_account_password": _PASSWORD}),
        (
            None,
            ["Aa1!refused_by_it", _PASSWORD],
            {"new_account_password": _PASSWORD, "new_account_passwords": ["Aa1!refused_by_it", _PASSWORD]},
        ),
        ({"username": "sam"}, [], {"username": "sam"}),
    ],
)
def test_the_output_names_each_password_that_the_block_typed(output: Any, typed: list[str], expected: Any) -> None:
    """The run ends without telling the customer the password of their account."""
    assert with_new_account_password(output, typed) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["completed", "canceled"])
async def test_the_customer_reads_the_password_however_the_run_ends(
    monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    """A run that is stopped after the sign-up loses the password of the account that it created."""
    stored: list[Any] = []

    async def store(**fields: Any) -> None:
        stored.append(fields["extracted_information"])

    monkeypatch.setattr(app.DATABASE.tasks, "update_task", store)
    code = "Kq83-ZT51"
    secrets = {"new_account_passwords": {_PLACEHOLDER: _PASSWORD}, "runtime_secret_values": {_PASSWORD, code}}
    _step, task, _loop, _post = await _run_execute_task_v3(
        monkeypatch,
        LoopOutcome(status, "signed up", extracted_output={"username": "sam"} if status == "completed" else None),
        on_loop_async=lambda run: run["on_new_account_password"](_PASSWORD),
        context_overrides=secrets,
        data_extraction_goal="Return the login.",
    )
    assert stored == [{"new_account_password": _PASSWORD}]
    if status == "completed":
        assert task.extracted_information == {"username": "sam", "new_account_password": _PASSWORD}

    answer = {"fields": [{"value": _PLACEHOLDER}]}
    extract = (SimpleNamespace(action_type=ActionType.EXTRACT), [SimpleNamespace(success=True, data=answer)])
    step = SimpleNamespace(status=StepStatus.completed, output=SimpleNamespace(actions_and_results=[extract]))
    monkeypatch.setattr(app.DATABASE.tasks, "get_task_steps", AsyncMock(return_value=[step]))
    monkeypatch.setattr(app, "WORKFLOW_CONTEXT_MANAGER", WorkflowContextManager())
    with skyvern_context.scoped(SkyvernContext(**secrets)):
        output = scrub_block_output({"extracted_information": stored[0], "note": f"code {code}"})
        extracted = await ForgeAgent().get_extracted_information_for_task(task)
        filled = PdfFillBlock._parse_llm_json_response(json.dumps(answer), expected_key="fields")
        kept = PdfFillBlock._parse_llm_json_response(json.dumps(answer), expected_key="fields", keep_placeholders=True)
    assert output["extracted_information"] == stored[0]
    assert code not in output["note"]
    assert extracted == filled == {"fields": [{"value": _PASSWORD}]}
    assert kept == answer

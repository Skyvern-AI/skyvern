"""What a workflow block is told of the earlier blocks of its run, read from the run's own rows."""

from __future__ import annotations

import datetime
from base64 import b64encode
from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from skyvern.forge import app
from skyvern.forge.agent import _taskv3_action_for_tool_call
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.core.skyvern_context import action_for_multi_field_totp_persistence
from skyvern.forge.sdk.db import unstored_run_texts
from skyvern.forge.sdk.db.agent_db import AgentDB
from skyvern.forge.sdk.db.models import TaskModel, WorkflowRunBlockModel
from skyvern.forge.sdk.workflow.context_manager import TrueCondition, WorkflowContextManager, WorkflowRunContext
from skyvern.forge.taskv3.earlier_blocks import read_block_record
from skyvern.forge.taskv3.goal_composition import (
    DETAILS_WITHHELD,
    REPORT_WITHHELD,
    GoalDirectives,
    LoopPass,
    RecordedError,
    compose_goal,
    earlier_block_rows,
)
from skyvern.utils.secret_redaction import REDACTED_SECRET_PLACEHOLDER
from skyvern.webeye.actions.actions import TASK_V3_ACTION_DESCRIPTION_PREFIX, ActionStatus

_SECRET = "north gate lantern"
_PIN = "4821"
_ONE_TIME_CODE = "493817"
_PLACEHOLDER = "placeholder_ab12"


@pytest.mark.asyncio
async def test_a_block_is_told_its_own_attempts_blocks_by_loop_pass_and_no_secret(
    sqlite_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Catches a secret, a typed text, or an API's answer in a later block's prompt, a missing submit of a try, of a
    code block's AI fallback, or of an agent step, an old attempt's submit, a wrong pass, the actions of one block told
    as another's beside the condition that led to this block, a condition told unchecked, a failure that the block's own
    closing words hide, words for customers' programs that take the room of another failure, a failure cut because it
    quotes such words, a submit that long errors push out, so that a later block sends it again, or a list without any
    action because a long run has more on record than the check for parts of a number gets through."""
    ids: dict[str, Any] = {"organization_id": "o_1", "workflow_run_id": "wr_1"}
    database = AgentDB("sqlite+aiosqlite://", db_engine=sqlite_engine)
    monkeypatch.setattr(app, "DATABASE", database)
    monkeypatch.setattr(app, "WORKFLOW_CONTEXT_MANAGER", WorkflowContextManager())
    context = WorkflowRunContext(
        workflow_title="t",
        workflow_id="w_1",
        workflow_permanent_id="wpid_1",
        workflow_run_id="wr_1",
        aws_client=MagicMock(get_secret=AsyncMock(return_value=None)),
    )
    context.secrets |= {_PLACEHOLDER: _SECRET, "placeholder_cd34": _PIN, "placeholder_ef56_password": "Winter2026!"}
    context.secrets |= {"placeholder_gh78_cvv": "605", "placeholder_ij90": "AB12-CD56"}
    context.runtime_otp_values |= {_ONE_TIME_CODE, "QX74"}
    context.started_run_secrets.append(({"placeholder_kl12": "5093"}, set()))
    coded, coded_by_started_run = (b64encode(f"user:{code}".encode()).decode() for code in (_PIN, "5093"))
    wrapped = f"{coded[:8]}\n{coded[8:]}"
    app.WORKFLOW_CONTEXT_MANAGER.workflow_run_contexts["wr_1"] = context
    send, book, look, save, confirm = (
        ("click", {"selector": f"#{name}"}) for name in ("send", "book", "look", "save", "confirm")
    )
    ask = [
        ("type", {"selector": "fill in north", "text": "north"}),
        ("select_option", {"selector": "ask for north", "label": "Weekly"}),
    ]
    digit_key = ("press_key", {"key": "7"})
    typed = [
        ("type", {"selector": "#field", "text": text}) for text in ("north", _PLACEHOLDER, _SECRET, _ONE_TIME_CODE, "7")
    ]
    key_pad = "#app main .sign-in-form .two-step-auth .one-time-code-entry .on-screen-key-pad .row button"
    code_keys = [("click", {"selector": f"{key_pad}#key0{digit}"}) for digit in _ONE_TIME_CODE]
    pin_keys = [("click", {"selector": name}) for name in ("#four", "#eight", "#two", "#one")]
    # Of the password: a letter from a list and one on a key that is named by its place.
    password_keys = [
        ("click", {"selector": "#shift"}),
        ("select_option", {"selector": "#first_letter", "label": "W"}),
        ("click", {"selector": "#pad :nth-child(9)"}),
    ]
    picked = [
        ("select_option", {"selector": "#list", "label": label})
        for label in (f"Door {_PIN}", _PLACEHOLDER, _SECRET, "Gate 60-5", "Lot ab12 cd56", wrapped, "2026-05-06")
    ]
    opened, built, masked = (
        ("navigate", {"url": f"https://a.test/{end}"})
        for end in ("48%2021", coded_by_started_run, REDACTED_SECRET_PLACEHOLDER)
    )
    floor = ("select_option", {"selector": "#floor", "label": "Upper"})
    code_tries = [password_keys, [*pin_keys, opened, built, floor]]
    # Several times what the prompt lists, and a check that doesn't get through all of it.
    invoices = [("click", {"selector": "Invoice 100 " * 20})] * 200
    monkeypatch.setattr(skyvern_context, "_PART_CHECK_STEPS", 30_000)
    # The AI fallback of a code block makes its task before its row, an agent step after that of the block it ran first.
    seconds_until_its_task = {"task": -1, "agent_step": 90}
    # Label, type, the run's attempt, the block around it, pass, report, and the actions of each try of the block.
    blocks: list[tuple[str, str, int, str | None, int | None, str | None, list[list[tuple[str, dict[str, str]]]]]] = [
        ("send_order", "navigation", 1, None, None, "Sent.", [[send]]),
        ("sign_in", "login", 2, None, None, "Signed in.", [invoices, [*typed, digit_key, *code_keys, *picked]]),
        ("enter_pin48_21", "code", 2, None, None, "Booked.", code_tries),
        ("Fallback to AI", "task", 2, "wrb_2", None, f"Sent {_SECRET}.", [[book]]),
        ("ask", "agent_step", 2, None, None, "Asked.", [ask]),
        ("look", "navigation", 2, "wrb_4", None, "Looked.", [[look, masked]]),
        ("call", "http_request", 2, None, None, "Refused.", []),
        ("save_all", "agent_step", 2, None, None, None, []),
        ("each_row", "for_loop", 2, "wrb_7", None, None, []),
        ("save_row", "navigation", 2, "wrb_8", 0, "Saved north.", [[typed[0], save], [confirm]]),
        ("send_row", "file_download", 2, "wrb_8", 0, "Sent to QX.", [[]]),
        ("sign_out", "navigation", 2, None, None, None, [[typed[1]]]),
        ("save_row", "navigation", 2, "wrb_8", 1, None, [[]]),
    ]
    # The report of the first one tells its failure. The other two failed after their browser part had ended well: the
    # newer one, then the older one, show the PIN, and the older one the end of a code that starts in a report.
    for_programs = "Customers' programs look for this sentence."
    failure = {5: "Looked.", 9: f"Door 1 or 74 is closed. {for_programs}", 10: "Door 4 or 8 or 2 is closed."}
    for number, (label, block_type, attempt, parent, index, report, tries) in enumerate(blocks):
        at = datetime.datetime(2026, 12, 29, 8, number)
        async with database.Session() as session:
            session.add(
                WorkflowRunBlockModel(
                    **ids,
                    workflow_run_block_id=f"wrb_{number}",
                    parent_workflow_run_block_id=parent,
                    task_id=f"tsk_{number}_{len(tries)}" if tries else None,
                    label=label,
                    block_type=block_type,
                    status="failed" if number in failure else "completed" if report else "running",
                    finish_reason=report,
                    failure_reason=failure.get(number),
                    attempt_number=attempt,
                    current_index=index,
                    created_at=at,
                )
            )
            for count in range(1, len(tries) + 1):
                session.add(
                    TaskModel(
                        **ids,
                        task_id=f"tsk_{number}_{count}",
                        order=0,
                        retry=0,
                        status="created",
                        url="https://a.test",
                        attempt_number=attempt,
                        created_at=at + datetime.timedelta(seconds=seconds_until_its_task.get(block_type, count)),
                    )
                )
            await session.commit()
        for count, actions in enumerate(tries, start=1):
            for order, (tool, args) in enumerate(actions):
                stored = {
                    "description": f"{TASK_V3_ACTION_DESCRIPTION_PREFIX}{tool}",
                    "intention": f'Clicked "{args["selector"]}"' if tool == "click" else "Typed into a field",
                }
                if block_type == "code":
                    stored = {"description": f"page.{tool} {args.get('selector') or args['url']}"}
                if block_type == "agent_step":
                    stored = {"intention": args["selector"], "created_by": "script"}
                action = _taskv3_action_for_tool_call(
                    tool,
                    args,
                    **ids,
                    **stored,
                    status=ActionStatus.completed,
                    task_id=f"tsk_{number}_{count}",
                    step_id="stp_1",
                    step_order=0,
                    action_order=order,
                )
                await database.workflow_params.create_action(
                    action=action_for_multi_field_totp_persistence(action, [_ONE_TIME_CODE])
                )
    monkeypatch.setattr(unstored_run_texts, "_VALUES_BY_TASK", {})
    whole = f"{failure[10]} {' '.join([for_programs] * 20)}"
    row = await database.observer.update_workflow_run_block(
        "wrb_10", "o_1", failure_reason=whole, short_failure_reason=failure[10]
    )
    assert row.failure_reason == whole

    task = await database.tasks.get_task("tsk_12_1", organization_id="o_1")
    assert task is not None
    condition = TrueCondition("route", "save_row", "Rows are left", MagicMock(), "https://a.test")
    record = await read_block_record(task, condition)

    assert record is not None
    assert record.passes == (LoopPass("each_row", 2),)
    assert [(block.label, block.passes, len(block.actions[-19:]), block.report) for block in record.earlier] == [
        ("sign_in", (), 19, REPORT_WITHHELD),
        ("code", (), 10, None),
        ("Fallback to AI", (), 1, REPORT_WITHHELD),
        ("ask", (), 2, REPORT_WITHHELD),
        ("look", (), 2, REPORT_WITHHELD),
        ("call", (), 0, None),
        ("save_row", (LoopPass("each_row", 1),), 3, "Saved [typed text]."),
        ("send_row", (LoopPass("each_row", 1),), 0, "Sent to QX."),
        ("sign_out", (), 1, None),
    ]
    prompt = compose_goal("Save the row.", GoalDirectives(earlier_blocks=record))
    keys = [args["selector"] for _, args in (*code_keys, *pin_keys, *password_keys)]
    hidden = ["#send", "north", "lantern", _PIN, "a.test", _ONE_TIME_CODE, _PLACEHOLDER, "7", "60-5", "cd56"]
    hidden.append(" ".join(wrapped.split()))
    reports = ["Signed in", "Booked", "Asked", "Looked", "Refused"]
    assert not [value for value in hidden + reports + keys if value in prompt]
    shown = [
        "#book",
        "ask for [typed text]",
        "#look",
        "#save",
        "#confirm",
        "#floor",
        "2026-05-06",
        "Saved [typed text].",
        'whether this is true: "Rows are left"',
        "is closed.",
        REPORT_WITHHELD,
    ]
    assert not [value for value in shown if value not in prompt]

    # With few actions on record, the older error has room too.
    few_actions = ("skyvern.forge.taskv3.earlier_blocks.MAX_ACTIONS_PER_TASK", 5)
    with monkeypatch.context() as patched:
        patched.setattr(*few_actions)
        prompt = compose_goal("Save the row.", GoalDirectives(earlier_blocks=await read_block_record(task)))
    assert prompt.count("is closed.") == 2
    assert not [value for value in (*hidden, "Door 4", "or 8", "or 2", "Door 1", "or 74") if value in prompt]

    monkeypatch.setattr(skyvern_context, "_PART_CHECK_STEPS", 0)
    prompt = compose_goal("Save the row.", GoalDirectives(earlier_blocks=await read_block_record(task, condition)))
    assert not [value for value in hidden + reports + keys + shown[:-1] if value in prompt]
    assert f"Typed into a text field; Clicked an element; Clicked an element; {DETAILS_WITHHELD}. It ended" in prompt

    context.secrets.clear()
    context.runtime_otp_values.clear()
    context.started_run_secrets.clear()
    record = await read_block_record(task)
    assert record is not None
    assert [(block.label, block.report) for block in record.earlier] == [
        ("sign_in", "Signed in."),
        ("enter_pin48_21", None),
        ("Fallback to AI", f"Sent {_SECRET}."),
        ("ask", "Asked."),
        ("look", "Looked."),
        ("call", None),
        ("save_row", "Saved [typed text]."),
        ("send_row", "Sent to QX."),
        ("sign_out", None),
    ]
    monkeypatch.setattr(*few_actions)
    record = await read_block_record(task)
    first_pass = (LoopPass("each_row", 1),)
    assert record is not None and record.errors == (
        RecordedError("send_row", first_pass, "failed", failure[10], 1),
        RecordedError("save_row", first_pass, "failed", failure[9], 1),
    )
    for token_budget in (250, 1_500):
        blocks_alone = earlier_block_rows(replace(record, errors=()), token_budget)
        rows = earlier_block_rows(replace(record, errors=record.errors * 50), token_budget)
        after = rows[len(blocks_alone) :]
        assert rows[: len(blocks_alone)] == blocks_alone and failure[10] in after[1] and len(after) < 100

    context.secrets["placeholder_mn34"] = "is"
    record = await read_block_record(task)
    assert record is not None and [error.text for error in record.errors] == [REPORT_WITHHELD] * 2

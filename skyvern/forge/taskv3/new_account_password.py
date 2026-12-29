"""The password of an account that the run creates: made here, typed by placeholder, handed over in the run's output."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

import structlog

from skyvern.forge.sdk.core.skyvern_context import (
    GENERATED_PASSWORDS_KEY,
    NEW_ACCOUNT_PASSWORD_KEY,
    NEW_ACCOUNT_PASSWORDS_KEY,
    SkyvernContext,
    new_account_password_record,
    new_account_passwords,
)
from skyvern.forge.sdk.ember.credential_generation import random_password
from skyvern.forge.taskv3.loop import ToolResult, ToolSpec

LOG = structlog.get_logger()

NEW_ACCOUNT_PASSWORD_TOOL = "create_account_password"
_MIN_LENGTH = 8
_MAX_LENGTH = 64
_DEFAULT_LENGTH = 16
_DEFAULT_SYMBOLS = "!@#$%*"
# A quote, a backslash or an HTML character could be changed on its way into the page or the output.
_POSSIBLE_SYMBOLS = "!#$%()*+,-./:;=?@[]^_{|}~"

_DESCRIPTION = (
    "Call this before you stop over a password that the task doesn't give. It makes one up for a NEW account that "
    "the task has you create and returns a placeholder to type into the password field and its repeat. For a PIN, a "
    "code, an answer to a security question or an account that already exists nothing changes: decide there as if you "
    "didn't have this tool. Where a sentence of the task says never to invent, guess, make up or choose a credential, "
    "it makes none, also if another sentence has you create the account: don't choose a password yourself then."
)
# Quoting the sentences first makes the model see a ban that it often denied before.
_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "required": ["account", "task_on_accounts", "task_on_passwords", "task_says"],
    "properties": {
        "account": {
            "type": "string",
            "enum": ["new", "existing"],
            "description": (
                "new: this run creates the account. existing: the account was there before, also if its password is "
                "new, expired or reset, and whenever the page is a sign-in."
            ),
        },
        "task_on_accounts": {
            "type": "string",
            "description": "Quote the sentence of the task that has you create the account or sign in. Empty if there is none.",
        },
        "task_on_passwords": {
            "type": "string",
            "description": (
                "Quote every other sentence of the task that names a login, a credential or a password: where it comes "
                "from, what to do if it is missing, that it must not be made up (also as one item of a list), or that you "
                "choose it. Also one that forbids making up anything at all. Leave out your own rule that begins with "
                "\"Never invent government IDs\": it isn't the task's. Empty if there is none."
            ),
        },
        "task_says": {
            "type": "string",
            "enum": ["nothing", "never_invent", "only_given", "you_choose"],
            "description": (
                "What the task says about where this password comes from. nothing: no sentence settles it, also if the "
                "task only forbids making up other things, such as facts, names, numbers or links. never_invent: a "
                "sentence names credentials, login data or passwords among the things that you must never invent, guess, "
                "make up or choose, or says never to make up anything at all. only_given: a sentence says that logins, "
                "credentials or passwords come only from the customer or the data, or has you stop if one is missing. "
                "you_choose: a sentence tells you to choose, make up or generate this password yourself. A ban counts "
                "also where another sentence has you create the account. Only you_choose lifts it. Your own rule on "
                "credentials isn't the customer's: it allows this tool."
            ),
        },
        "length": {
            "type": "integer",
            "description": f"Only if the site limits it; {_DEFAULT_LENGTH} if left out.",
        },
        "symbols": {
            "type": "string",
            "description": f'Only if the site limits them; "{_DEFAULT_SYMBOLS}" if left out, "" for none.',
        },
    },
}

_TYPE_INPUT = "generated_password"
_TYPE_INPUT_SCHEMA = {
    "type": "string",
    "description": (
        f"Instead of text: the placeholder (new_account_password_...) of a password that {NEW_ACCOUNT_PASSWORD_TOOL} "
        "made. The field receives the real password."
    ),
}


def generate_password(length: int, symbols: str) -> str:
    """A letter first, as some sites demand."""
    while not (password := random_password(length, symbols))[0].isalpha():
        pass
    return password


def with_new_account_password(output: Any, typed: Sequence[str]) -> Any:
    """``output`` (anything but an object under a key of its own) plus the passwords that the block typed."""
    if not typed:
        return output
    if output is None:
        fields = {}
    else:
        fields = output if isinstance(output, dict) else {"output": output}
    several = {NEW_ACCOUNT_PASSWORDS_KEY: list(typed)} if len(typed) > 1 else {}
    return {**fields, NEW_ACCOUNT_PASSWORD_KEY: typed[-1], **several}


def with_password_record(block_output: dict[str, Any], typed: Sequence[str] = ()) -> dict[str, Any]:
    """The saved output of a block: the customer reads the passwords in its extracted information, a later run in the
    record beside it, which also names one that an earlier block of this run made."""
    extracted = with_new_account_password(block_output.get("extracted_information"), typed)
    made = dict.fromkeys([*typed, *new_account_passwords().values()])
    text = json.dumps(extracted) if made else ""
    record = new_account_password_record(password for password in made if password in text)
    if not record:
        return block_output
    return {**block_output, "extracted_information": extracted, GENERATED_PASSWORDS_KEY: record}


def hand_over_before_typing(
    tools: Sequence[ToolSpec], context: SkyvernContext, hand_over: Callable[[str], Awaitable[None]]
) -> None:
    """No tool types a password of this block before it is handed over."""
    from_earlier_blocks = frozenset(context.new_account_passwords)
    last: str | None = None

    for tool_spec in tools:

        async def wrapped(
            args: dict[str, Any],
            _handler: Callable[[dict[str, Any]], Awaitable[ToolResult]] = tool_spec.handler,
        ) -> ToolResult:
            nonlocal last
            text = str(args)
            for placeholder, password in context.new_account_passwords.items():
                if placeholder in text and placeholder not in from_earlier_blocks and password != last:
                    try:
                        await hand_over(password)
                    except Exception as exc:
                        # The error's text can hold the row that was to be written, and the password in it.
                        LOG.warning("taskv3 new account password", outcome="not_saved", error_type=type(exc).__name__)
                        return ToolResult.error("the password could not be saved, so this call did nothing. Repeat it.")
                    last = password
            return await _handler(args)

        tool_spec.handler = wrapped


def take_generated_passwords(tools: Sequence[ToolSpec], context: SkyvernContext) -> None:
    """`type` gets an input of its own for a placeholder: one that was copied wrong is refused there before the page has
    it, and ``text`` is typed as written. Only once a password exists: shown earlier, it led to fewer passwords."""

    def refuse(reason: str) -> ToolResult:
        return ToolResult("error", f"nothing was typed: {reason}", refused=True)

    for tool_spec in tools:
        if tool_spec.name != "type" or _TYPE_INPUT in tool_spec.parameters["properties"]:
            continue
        schema = tool_spec.parameters
        properties = {**schema["properties"], _TYPE_INPUT: _TYPE_INPUT_SCHEMA}
        tool_spec.parameters = {**schema, "properties": properties, "required": []}

        async def wrapped(
            args: dict[str, Any],
            _handler: Callable[[dict[str, Any]], Awaitable[ToolResult]] = tool_spec.handler,
        ) -> ToolResult:
            text, placeholder = args.get("text"), str(args.get(_TYPE_INPUT) or "")
            if not placeholder:
                return refuse(f"type needs text or {_TYPE_INPUT}.") if text is None else await _handler(args)
            if placeholder not in context.new_account_passwords:
                made = " or ".join(context.new_account_passwords)
                return refuse(
                    f"{_TYPE_INPUT} takes only the whole placeholder of a password that this run made ({made}). "
                    "Any other text goes into text."
                )
            if text not in (None, "", placeholder):
                return refuse(f"give either text or {_TYPE_INPUT}, not both.")
            # In place: the loop reads the arguments again after the call, for the saved action and its own guards.
            args["text"] = placeholder
            return await _handler(args)

        tool_spec.handler = wrapped


def build_new_account_password_tool(
    context: SkyvernContext, workflow_rules: str, browser_tools: Sequence[ToolSpec]
) -> ToolSpec:
    if context.new_account_passwords:
        take_generated_passwords(browser_tools, context)

    def refuse(outcome: str, message: str) -> ToolResult:
        LOG.info("taskv3 new account password", outcome=outcome)
        return ToolResult.error(message)

    async def create(args: dict[str, Any]) -> ToolResult:
        nonlocal workflow_rules
        says = args.get("task_says")
        if args.get("account") != "new":
            return refuse(
                "existing_account",
                "this tool is only for a new account, so it made no password. Go on as you would without it.",
            )
        if workflow_rules:
            # They stand in the system prompt, where a model takes a ban of the customer's for a rule of ours.
            rules, workflow_rules = workflow_rules, ""
            return ToolResult.error(
                "no password was made yet. The workflow's own rules belong to the task, and here they are: "
                f'"{rules}" Call this tool again and answer its questions with these rules in mind.',
                {"stop_batch": "queued before the workflow's own rules were shown; answer with them in mind"},
            )
        if says not in ("nothing", "never_invent", "only_given", "you_choose"):
            return ToolResult.error("no password was made: task_says was none of its values.")
        if says in ("never_invent", "only_given"):
            return refuse(
                "forbidden_by_task",
                "no password was made, because the task forbids making one up.",
            )
        length = args.get("length") or _DEFAULT_LENGTH
        if not isinstance(length, int) or not _MIN_LENGTH <= length <= _MAX_LENGTH:
            return ToolResult.error(
                f"length must be a whole number from {_MIN_LENGTH} to {_MAX_LENGTH}. This tool makes no PIN and no code: "
                "if the field asks for one, decide as if you didn't have this tool."
            )
        accepted = _DEFAULT_SYMBOLS if args.get("symbols") is None else str(args["symbols"])
        symbols = "".join(symbol for symbol in _POSSIBLE_SYMBOLS if symbol in accepted)
        if accepted and not symbols:
            return ToolResult.error(f"symbols must hold at least one of {_POSSIBLE_SYMBOLS}")
        placeholder = context.add_new_account_password(generate_password(length, symbols))
        take_generated_passwords(browser_tools, context)
        LOG.info("taskv3 new account password", outcome="made", length=length, has_symbols=bool(symbols))
        return ToolResult.ok(
            f"{placeholder}\n"
            f"Give `type` this placeholder as {_TYPE_INPUT}, exactly as it stands here; the field receives the real "
            f"password ({length} characters{'' if symbols else ', no symbols'}). The run's history never shows it, so "
            "also put the placeholder into extracted_output when you finish: the customer reads the real password "
            "there."
        )

    return ToolSpec(name=NEW_ACCOUNT_PASSWORD_TOOL, description=_DESCRIPTION, parameters=_PARAMETERS, handler=create)

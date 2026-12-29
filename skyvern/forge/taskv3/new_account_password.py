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
# Nothing reads `task_on_logins`: quoting the sentences first makes the model see a ban that it often denied before.
_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "required": ["account", "task_on_logins", "forbidden"],
    "properties": {
        "account": {
            "type": "string",
            "enum": ["new", "existing"],
            "description": (
                "new: this run creates the account. existing: the account was there before, also if its password is "
                "new, expired or reset."
            ),
        },
        "task_on_logins": {
            "type": "string",
            "description": (
                "Quote every sentence of the task that speaks about a login, an account, a credential or a password, "
                'each with the sentence after it (a ban may only say "Never invent it"). Empty if there is none.'
            ),
        },
        "forbidden": {
            "type": "boolean",
            "description": (
                "true if any sentence or rule of the task says never to invent, guess, make up or choose a credential, "
                "login data or a password, of whatever kind. Look through the whole task for one, also where another "
                "sentence has you create the account. Only a sentence that tells you to choose the password lifts such "
                "a ban."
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


def build_new_account_password_tool(context: SkyvernContext) -> ToolSpec:
    def refuse(outcome: str, message: str) -> ToolResult:
        LOG.info("taskv3 new account password", outcome=outcome)
        return ToolResult.error(message)

    async def create(args: dict[str, Any]) -> ToolResult:
        forbidden = args.get("forbidden")
        if args.get("account") != "new":
            return refuse(
                "existing_account",
                "this tool is only for a new account, so it made no password. Go on as you would without it.",
            )
        if not isinstance(forbidden, bool):
            return ToolResult.error("no password was made: forbidden was not true or false.")
        if forbidden:
            return refuse(
                "forbidden_by_task",
                "no password was made, because the task forbids making one up.",
            )
        length = args.get("length") or _DEFAULT_LENGTH
        if not isinstance(length, int) or not _MIN_LENGTH <= length <= _MAX_LENGTH:
            return ToolResult.error(f"length must be a whole number from {_MIN_LENGTH} to {_MAX_LENGTH}")
        accepted = _DEFAULT_SYMBOLS if args.get("symbols") is None else str(args["symbols"])
        symbols = "".join(symbol for symbol in _POSSIBLE_SYMBOLS if symbol in accepted)
        if accepted and not symbols:
            return ToolResult.error(f"symbols must hold at least one of {_POSSIBLE_SYMBOLS}")
        placeholder = context.add_new_account_password(generate_password(length, symbols))
        LOG.info("taskv3 new account password", outcome="made", length=length, has_symbols=bool(symbols))
        return ToolResult.ok(
            f"password: {placeholder}\n"
            "Type this placeholder exactly as given; the field receives the real password "
            f"({length} characters{'' if symbols else ', no symbols'}). The run's history never shows it, so also put "
            "the placeholder into extracted_output when you finish: the customer reads the real password there."
        )

    return ToolSpec(name=NEW_ACCOUNT_PASSWORD_TOOL, description=_DESCRIPTION, parameters=_PARAMETERS, handler=create)

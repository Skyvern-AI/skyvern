from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from typing import TypeVar

import structlog
from fastapi import HTTPException
from pydantic import BaseModel

from skyvern.forge import app
from skyvern.forge.prompts import prompt_engine
from skyvern.forge.sdk.api.llm.api_handler import LLMAPIHandler
from skyvern.forge.sdk.api.llm.api_handler_factory import (
    LLMAPIHandlerFactory,
    get_org_aware_primary_llm_api_handler,
)
from skyvern.forge.sdk.api.llm.config_registry import LLMConfigRegistry
from skyvern.forge.sdk.api.llm.custom_llm_registry import prepare_org_llm_runtime
from skyvern.forge.sdk.employees.prompt import quoted
from skyvern.forge.sdk.schemas.employees import (
    LastChange,
    LineChange,
    LineHeading,
    NewLine,
    StoredEmployee,
    Suggestion,
    SuggestRequest,
    TalkEntry,
)
from skyvern.forge.sdk.settings_manager import SettingsManager

LOG = structlog.get_logger(__name__)
_MODEL_NAME = "claude-sonnet-5-6-medium"
_T = TypeVar("_T")


class Understood(BaseModel):
    title: str
    lines: list[NewLine]
    settled: dict[str, str | None]


class _Answer(BaseModel):
    changes: list[LineChange]
    answer: str | None


def _handler() -> LLMAPIHandler:
    # Smaller models leave out facts from a description.
    llm_key = SettingsManager.get_settings().get_model_name_to_llm_key().get(_MODEL_NAME, {}).get("llm_key")
    default = app.LLM_API_HANDLER
    if llm_key and LLMConfigRegistry.is_registered(llm_key):
        default = LLMAPIHandlerFactory.get_llm_api_handler(llm_key)
    return get_org_aware_primary_llm_api_handler(default=default)


async def _ask(organization_id: str, prompt_name: str, read: Callable[[object], _T], **values: str | bool) -> _T:
    try:
        async with asyncio.timeout(45):
            await prepare_org_llm_runtime(app.DATABASE, organization_id)
            prompt = prompt_engine.load_prompt(prompt_name, **values)
            answer = await _handler()(prompt=prompt, prompt_name=prompt_name, organization_id=organization_id)
            return read(answer)
    except Exception as error:
        LOG.warning(
            "Could not get an answer about employee responsibilities",
            prompt_name=prompt_name,
            organization_id=organization_id,
            error_type=type(error).__name__,
        )
        raise HTTPException(502, "Our AI didn't answer. Try again.") from None


async def understand(organization_id: str, description: str, first_name: str) -> Understood:
    def read(answer: object) -> Understood:
        understood = Understood.model_validate(answer)
        title = one_line(understood.title)
        understood.title = title[:1].upper() + title[1:]
        understood.lines = [
            NewLine(heading=line.heading, text=text) for line in understood.lines if (text := one_line(line.text))
        ]
        return understood

    return await _ask(
        organization_id,
        "employee-responsibilities-from-description",
        read,
        first_name=first_name,
        text=quoted(description),
    )


async def suggest(employee: StoredEmployee, request: SuggestRequest) -> Suggestion:
    first_name = employee.first_name

    def read(answer: object) -> Suggestion:
        result = _Answer.model_validate(answer)
        changes = _real_changes(result.changes, request.lines)
        return Suggestion(changes=changes, said=_said(changes, result.answer, first_name))

    return await _ask(
        employee.organization_id,
        "employee-responsibilities-change",
        read,
        first_name=first_name,
        lines=_numbered(request.lines, first_name),
        talk=_talk_text(request.talk, first_name),
        last=_last_text(request.last, request.lines),
        text=quoted(request.text),
        training=employee.status == "training",
        no_task=not any(line.heading == "does" for line in request.lines),
    )


def one_line(text: str) -> str:
    return " ".join(text.split())


def _heading_names(first_name: str) -> dict[LineHeading, str]:
    return {"does": f"What {first_name} does", "asks_first": "Asks you first", "never": "Never"}


def _numbered(lines: Sequence[NewLine], first_name: str) -> str:
    """`lines` come in the page's order, so a line's number is its place plus one."""
    parts = []
    for heading, name in _heading_names(first_name).items():
        own = [f"{number}. {one_line(line.text)}" for number, line in enumerate(lines, 1) if line.heading == heading]
        parts.append("\n".join([f"{name} ({heading})", *(own or ["(no line)"])]))
    return "\n\n".join(parts)


def _talk_text(talk: Sequence[TalkEntry], first_name: str) -> str:
    return "\n".join(quoted(f"{'The person' if entry.by == 'person' else first_name}: {entry.text}") for entry in talk)


def _last_text(last: Sequence[LastChange], lines: Sequence[NewLine]) -> str:
    parts = []
    for change in last:
        place, was = change.line, change.was
        if was is None:
            if place is not None:
                parts.append(f"- Line {place + 1} is new.")
        elif place is None:
            parts.append(f"- Taken out: {one_line(was.text)} ({was.heading})")
        else:
            moved = f" ({was.heading})" if was.heading != lines[place].heading else ""
            parts.append(f"- Line {place + 1} was before: {one_line(was.text)}{moved}")
    return "\n".join(parts)


_STEPS = {
    "pay": ("paying", "paying for anything else"),
    "delete": ("deleting something", "deleting anything else"),
    "write": ("writing to somebody new", "writing to anybody else who's new"),
}


def skyverns_line(settled: Mapping[str, str | None]) -> str:
    """What a person decides about a step has a line of its own. Skyvern's line still asks about the rest."""
    steps = [rest if one_line(settled.get(step) or "") else whole for step, (whole, rest) in _STEPS.items()]
    return f"Before {steps[0]}, {steps[1]}, or {steps[2]}"


def _real_changes(answer: Sequence[LineChange], lines: Sequence[NewLine]) -> list[LineChange]:
    """The model counts lines from one. The page counts from zero."""
    changes = []
    seen: set[int] = set()
    for change in answer:
        number, heading = change.line, change.heading
        text = one_line(change.text or "") or None
        if number is None:
            if text:
                changes.append(LineChange(line=None, heading=heading, text=text))
            continue
        if not 1 <= number <= len(lines) or number in seen:
            raise ValueError("The answer names a line that isn't there, or one line twice")
        seen.add(number)
        old = lines[number - 1]
        if text is None:
            changes.append(LineChange(line=number - 1, heading=old.heading, text=None))
        elif (heading, text) != (old.heading, one_line(old.text)):
            changes.append(LineChange(line=number - 1, heading=heading, text=text))
    return changes


_NUMBERS = ("no", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine")


def _count(number: int) -> str:
    return _NUMBERS[number] if number < len(_NUMBERS) else str(number)


def _said(changes: Sequence[LineChange], answer: str | None, first_name: str) -> str:
    """Our code says what has changed, so it's always true. Without a change it's the model's answer."""
    if not changes:
        return answer or "I didn't change anything. Can you say it in other words?"
    names = _heading_names(first_name)
    groups = Counter(
        ("added" if change.line is None else "changed" if change.text else "took out", change.heading)
        for change in changes
    )
    if len(groups) > 2:
        return f"I made {_count(len(changes))} changes. Is that right?"
    parts: list[str] = []
    before: tuple[str, str] | None = None
    for (what, heading), number in groups.items():
        verb = "" if before and what == before[0] else f"{what} "
        noun = "" if before else " line" if number == 1 else " lines"
        place = "there" if before and heading == before[1] else f"under “{names[heading]}”"
        parts.append(f"{verb}{_count(number)}{noun} {place}")
        before = (what, heading)
    return f"I {' and '.join(parts)}. Is that right?"

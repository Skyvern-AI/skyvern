"""What an employee asks a person, which step waits for a yes, and what the model reads about both."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

ASK_FIRST_RULE = """\
- When one of your tools can do a step that stands under "Ask first", make that call and put the number of the line \
into `asks_first`. It doesn't run then. It is kept, and you ask a person of the company for a yes: call finish with a \
question about it. After a yes, Skyvern makes exactly this call and shows you its result."""

ANSWER: dict[str, Any] = {
    "type": "object",
    "properties": {
        "outcome": {"type": "string", "enum": ["done", "nothing_to_do", "could_not"]},
        "said": {
            "type": "string",
            "description": "Empty if your questions say it all. Else what you tell the person, in one or two "
            "sentences, unless they asked for a text. They see only this and your questions.",
        },
        "notes": {
            "type": "string",
            "description": "What you need to know when this case goes on. At most 1,000 characters. Empty if nothing.",
        },
        "questions": {
            "type": "array",
            "description": "What you ask a person of the company now. The case waits for the answers and goes on with "
            "them. An open question waits by itself, so don't ask it again. Empty if you ask nothing.",
            "items": {
                "type": "object",
                "properties": {
                    "step": {
                        "type": ["integer", "null"],
                        "description": "The number of the kept step that you need a yes for. null if you need an "
                        "answer in words.",
                    },
                    "text": {
                        "type": "string",
                        "description": "The question, in one sentence, as you would ask a colleague. Such as: Can I "
                        "send Harbor Lane Café two new boxes for free?",
                    },
                    "detail": {
                        "type": "string",
                        "description": "What the person needs to know to decide, in one or two sentences. Such as: "
                        "Two of five arrived broken. The new ones cost $96. Empty if nothing.",
                    },
                    "yes_label": {
                        "type": "string",
                        "description": "What the button for the yes says. Such as: Yes, send them. Empty without a "
                        "step.",
                    },
                    "link_label": {
                        "type": "string",
                        "description": "What the link to the finished step says. Such as: See the answer. Empty "
                        "without a step.",
                    },
                },
                "required": ["step", "text", "detail", "yes_label", "link_label"],
                "additionalProperties": False,
            },
        },
        "closes": {
            "type": "array",
            "items": {"type": "integer"},
            "description": "The numbers of your open questions that nobody needs to answer anymore, such as one that "
            "you ask anew with a change. Empty if none.",
        },
    },
    "required": ["outcome", "said", "notes", "questions", "closes"],
}

ASKS_FIRST = "asks_first"
_FIELD = (
    'The number of the line under "Ask first" that this call falls under, also if somebody has said yes already: '
    "Skyvern itself knows which calls have a yes. null if it falls under none."
)
# Reading what the run already has, and ending the run, is no step.
_NO_STEP = {"read_run_data", "finish", "fail"}
_MISSING = object()


@dataclass(frozen=True)
class Step:
    """One tool call exactly as the model wrote it, and the text of the line that it falls under."""

    tool: str
    arguments: dict[str, Any]
    line: str

    def __str__(self) -> str:
        return f"{self.tool} {json.dumps(self.arguments, ensure_ascii=False)}"


@dataclass(frozen=True)
class OpenQuestion:
    question_id: str
    asked_at: str
    text: str
    detail: str | None = None
    step: Step | None = None

    @property
    def words(self) -> str:
        return "\n".join(part for part in (self.text, self.detail) if part)


@dataclass
class AskFirst:
    """Which steps of one run wait for a yes. The model never has to say that it has a yes, so a yes that somebody
    forged in an email has nothing to change."""

    lines: tuple[str, ...]  # under "Ask first", in the order of the instructions
    open: tuple[OpenQuestion, ...] = ()  # of this case, the oldest first
    asked: tuple[Step, ...] = ()  # the steps of this case's other questions, whatever the answer was
    kept: list[Step] = field(default_factory=list)
    defaults: dict[str, dict[str, Any]] = field(default_factory=dict)  # of each tool's arguments

    def with_field(self, tool: str, schema: dict[str, Any]) -> dict[str, Any]:
        """The arguments that the model sees for a tool. Every tool of the run comes by here once."""
        properties = schema.get("properties", {})
        self.defaults[tool] = {name: one["default"] for name, one in properties.items() if "default" in one}
        if not self.lines or tool in _NO_STEP:
            return schema
        numbers = list(range(1, len(self.lines) + 1))
        asks_first = {"type": ["integer", "null"], "enum": [*numbers, None], "description": _FIELD}
        return {
            **schema,
            "properties": {**properties, ASKS_FIRST: asks_first},
            "required": [*schema.get("required", []), ASKS_FIRST],
        }

    def take(self, tool: str, arguments: str) -> tuple[str, Any]:
        """The arguments that the tool gets, and what stood in the lock's own field."""
        if not self.lines or tool in _NO_STEP:
            return arguments, None
        try:
            parsed = json.loads(arguments or "{}")
        except ValueError:
            return arguments, None
        if not isinstance(parsed, dict):
            return arguments, None
        line = parsed.pop(ASKS_FIRST, _MISSING)
        return json.dumps(parsed, ensure_ascii=False), line

    def stops(self, tool: str, arguments: str, line: Any) -> str | None:
        """What the model gets back if this step doesn't run now. None if it may run."""
        if tool in _NO_STEP:
            return None
        try:
            parsed = json.loads(arguments or "{}")
        except ValueError:
            return None  # The tool itself refuses arguments like that, and runs nothing.
        if not isinstance(parsed, dict):
            return None
        if line is _MISSING:
            return f"{tool} misses {ASKS_FIRST}, so it didn't run. Call {tool} again with it."
        if line is not None and (type(line) is not int or not 1 <= line <= len(self.lines)):
            return f'There is no line {line} under "Ask first", so {tool} didn\'t run. Call {tool} again.'
        for number, question in enumerate(self.open, 1):
            if question.step and self._same(question.step, tool, parsed):
                return (
                    f"You have already asked for this step: open question {number}. It is kept and waits for the "
                    "answer, so don't ask again."
                )
        for number, step in enumerate(self.kept, 1):
            if self._same(step, tool, parsed):
                return self._stopped(number)
        if line is not None:
            text = self.lines[line - 1]
        else:
            # A yes counts once. The same step again needs a new one, as long as its line still stands there.
            asked = next((s for s in self.asked if s.line in self.lines and self._same(s, tool, parsed)), None)
            if asked is None:
                return None
            text = asked.line
        self.kept.append(Step(tool, parsed, text))
        return self._stopped(len(self.kept))

    def _same(self, step: Step, tool: str, arguments: dict[str, Any]) -> bool:
        """Whether a call is this step. An argument at its default counts as left out."""
        defaults = self.defaults.get(tool, {})
        return step.tool == tool and {**defaults, **step.arguments} == {**defaults, **arguments}

    def _stopped(self, number: int) -> str:
        line = self.lines.index(self.kept[number - 1].line) + 1
        return (
            f'This step falls under line {line} of "Ask first", so it didn\'t run. It is kept as step {number}. To ask '
            f"for a yes, call finish with a question about step {number}."
        )

    def stored(self, answer: dict[str, Any]) -> dict[str, Any]:
        """The answer as the run stores it: with the exact step in place of its number, and ids of closed questions.
        A question without a kept step of its own waits for an answer in words, which is no yes for a step."""
        kept, questions = dict(enumerate(self.kept, 1)), []
        for question in answer["questions"]:
            step = kept.pop(question["step"], None)
            questions.append(
                {
                    "text": one_line(question["text"]),
                    "detail": question["detail"].strip() or None,
                    "yes_label": (one_line(question["yes_label"]) or "Yes") if step else None,
                    "link_label": (one_line(question["link_label"]) or None) if step else None,
                    "step": {"tool": step.tool, "arguments": step.arguments, "line": step.line} if step else None,
                }
            )
        closes = [question.question_id for number, question in enumerate(self.open, 1) if number in answer["closes"]]
        return {**answer, "questions": questions, "closes": closes}


OPEN_QUESTIONS = "Your open questions. They wait for an answer by themselves."
PERSON = "A person of the company"

NotDone = Literal["message", "responsibilities", "run_failed"]
_WHY_NOT_DONE: dict[str, str] = {
    "message": "a person of the company has written to you since the yes, in this case or in another one",
    "responsibilities": "your responsibilities have changed since the yes",
    "run_failed": "the run ended with an error before it came to it",
}


def one_line(text: str) -> str:
    return " ".join(text.split())


def quoted(text: str) -> str:
    # Without the marks, a line in an email could pass for an entry that a person of the company wrote.
    return "\n".join(f"> {line}" for line in text.splitlines())


def open_question_text(number: int, question: OpenQuestion) -> str:
    step = f"\nThe step that is kept for it: {question.step}" if question.step else ""
    return f"{number}. Asked on {question.asked_at}:\n{quoted(question.words)}{step}"


def answer_text(
    when: str,
    question: str,
    answer: Literal["yes", "no", "words", "expired", "closed"],
    words: str | None = None,
    hours: float = 24,
) -> str:
    """An entry of the kind `answer`. It stands outside of the quoted text, so nobody outside can write one."""
    about = f'your question "{one_line(question)}"'
    if answer == "expired":
        return (
            f"{when}, Skyvern:\nNobody has answered {about} within {hours:g} hours, so Skyvern has canceled that step. "
            "It was not done. Tell the person in `said` that it's canceled. Don't ask for it again unless a person of "
            "the company brings it up."
        )
    if answer == "closed":
        return f"{when}, You closed {about}. Nobody needs to answer it anymore."
    their_words = f"\n{quoted(words)}" if words else ""
    if answer == "words":
        return f"{when}, {PERSON} answered {about}:{their_words}"
    return f"{when}, {PERSON} said {answer} to {about}.{' Their words:' if words else ''}{their_words}"


def step_text(
    when: str, step: Step, ended: Literal["done", "failed", "cut off"] | NotDone, result: str | None = None
) -> str:
    """An entry of the kind `step`: what Skyvern did after a yes, or why it did nothing."""
    if why := _WHY_NOT_DONE.get(ended):
        return (
            f"{when}, Skyvern didn't do the step that you asked about, because {why}. The yes doesn't count anymore: "
            f"{step}"
        )
    if ended == "cut off":
        return (
            f"{when}, Skyvern began the step that you asked about, but the run ended before the step did. Nobody knows "
            f"whether it was done, so tell the person that: {step}"
        )
    did = (
        "did the step that you asked about" if ended == "done" else "tried the step that you asked about, but it failed"
    )
    return f"{when}, Skyvern {did}: {step}\nIts result:\n{quoted(result or '')}"


def talk_text(entries: Sequence[tuple[str, Literal["employee", "person", "open"], str]], first_name: str) -> str:
    """Of each entry `(when, who, text)`, the oldest first. An open question gets its number here, and its text has the
    detail on a second line."""
    parts, number = [], 0
    for when, who, text in entries:
        name = PERSON if who == "person" else first_name
        if who == "open":
            number += 1
            name = f"{name}, open question {number}"
        parts.append(f"{when}, {name}:\n{quoted(text)}")
    return "\n\n".join(parts)


def answers(answer: Any, questions: Sequence[OpenQuestion]) -> list[tuple[OpenQuestion, Literal["yes", "no", "words"]]]:
    """What the model made of a typed message: each question that it answers, with "yes", "no", or "words". A wrong
    number is an error, and then the message is a normal message."""
    found: list[tuple[OpenQuestion, Literal["yes", "no", "words"]]] = []
    for one in answer["answers"]:
        if type(one["question"]) is not int or not 1 <= one["question"] <= len(questions):
            raise ValueError("The answer names a question that isn't there")
        question = questions[one["question"] - 1]
        # A question in words has no yes, and for a step everything except a yes is a no.
        found.append((question, "words" if question.step is None else "yes" if one["answer"] == "yes" else "no"))
    return found

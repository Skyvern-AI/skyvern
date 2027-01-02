"""Where the last press of a Task V3 tool call was received, kept free of the browser driver so the loop can log it."""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, NamedTuple, TypeAlias

if TYPE_CHECKING:
    from playwright.async_api import Frame, Page

# `outer_document` is a document that contains the target's frame; `unread` is a reading that failed (the document
# was replaced, the frame detached, or a read raised).
PressLanded: TypeAlias = Literal[
    "target",
    "target_label",
    "target_container",
    "same_document_other",
    "outer_document",
    "none",
    "unread",
    "not_sent",
]
LANDED_KINDS: frozenset[str] = frozenset(
    ("target", "target_label", "target_container", "same_document_other", "outer_document")
)
TARGET_KINDS: frozenset[str] = frozenset(("target", "target_label", "target_container"))


class PressReading(NamedTuple):
    landed: PressLanded
    # The receiving element as `tag "name"`, set only when an armed document recorded the press.
    element: str = ""


@dataclass(frozen=True)
class ArmedPress:
    token: str
    # The target's document first, then each document up the parent_frame chain, with whether its arming took.
    docs: tuple[tuple[Page | Frame, bool], ...]
    budget_left_s: float


_NOT_SENT = PressReading("not_sent")
press_reading_var: ContextVar[PressReading] = ContextVar("taskv3_press_reading", default=_NOT_SENT)
armed_press_var: ContextVar[ArmedPress | None] = ContextVar("taskv3_armed_press", default=None)
# The error with which the driver ended the last press. Only the covers of hidden values ask for it: what the agent is
# told goes by the reading alone.
press_error_var: ContextVar[Exception | None] = ContextVar("taskv3_press_error", default=None)
# Whether the record of a press keeps the words of its target, because the covers could not read them before it.
keep_pressed_words_var: ContextVar[bool] = ContextVar("taskv3_keep_pressed_words", default=False)


def press_reading() -> PressReading:
    return press_reading_var.get()


def reset_press_reading() -> None:
    press_reading_var.set(_NOT_SENT)
    armed_press_var.set(None)
    press_error_var.set(None)
    keep_pressed_words_var.set(False)

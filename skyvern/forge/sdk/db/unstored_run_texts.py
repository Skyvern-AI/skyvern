"""Texts that a run, or the run that waits for it, reads back from rows although its organization stores none."""

from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

_VALUES_BY_TASK: dict[str, dict[str, Any]] = {}
_REMEMBERED_HERE: ContextVar[set[str] | None] = ContextVar("tasks_with_unstored_texts", default=None)
_WHOLE_OUTPUTS: ContextVar[dict[str, Any] | None] = ContextVar("whole_outputs_of_a_child_run", default=None)


def remember(task_id: str | None, row_id: str, value: Any) -> None:
    if not task_id:
        return
    _VALUES_BY_TASK.setdefault(task_id, {})[row_id] = value
    if (here := _REMEMBERED_HERE.get()) is not None:
        here.add(task_id)


def recall(task_id: str | None, row_id: str) -> Any:
    return _VALUES_BY_TASK.get(task_id, {}).get(row_id) if task_id else None


def forget(task_ids: Iterable[str]) -> None:
    for task_id in task_ids:
        _VALUES_BY_TASK.pop(task_id, None)


@contextmanager
def forgotten_at_exit() -> Iterator[None]:
    """Frees what this run attempt remembers, also when it ends before its clean-up."""
    task_ids: set[str] = set()
    token = _REMEMBERED_HERE.set(task_ids)
    try:
        yield
    finally:
        _REMEMBERED_HERE.reset(token)
        forget(task_ids)


def hand_to_parent(output_parameter_id: str, output: Any, *, row_is_whole: bool) -> None:
    """Gives the run that waits for this one an output that its row holds only in part, as a whole row would hold it."""
    # db.utils imports this module.
    from skyvern.forge.sdk.db.utils import as_stored_json  # noqa: PLC0415

    if (outputs := _WHOLE_OUTPUTS.get()) is None:
        return
    if row_is_whole:
        # An earlier round of a loop may have handed one over.
        outputs.pop(output_parameter_id, None)
    else:
        outputs[output_parameter_id] = as_stored_json(output)


@contextmanager
def whole_outputs_of_child() -> Iterator[dict[str, Any]]:
    """Collects, by output parameter, the outputs of the run inside that its rows hold only in part."""
    outputs: dict[str, Any] = {}
    token = _WHOLE_OUTPUTS.set(outputs)
    try:
        yield outputs
    finally:
        _WHOLE_OUTPUTS.reset(token)

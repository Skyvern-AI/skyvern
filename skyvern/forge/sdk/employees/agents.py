"""What an employee reads about a run of an agent that it follows. No database, no clock, and no model in here."""

from __future__ import annotations

import json
import re
from collections import deque
from collections.abc import Collection, Mapping, Sequence
from typing import Any

from skyvern.forge.sdk.core.skyvern_context import note_recorded_new_account_passwords
from skyvern.forge.sdk.employees.questions import one_line, quoted
from skyvern.forge.sdk.services.browser_session_artifacts import redact_downloaded_files
from skyvern.utils.redacted_input_values import scrub_redacted_values_from_bytes

MAX_RESULT = 12_000  # characters, of all steps together
MAX_STEP = 8_000
MAX_REASON = 2_000
_CUT = "(cut off here)"
_LEFT_OUT = "gave back is left out here.)"
_ENDED = {"done": "is done", "failed": "has failed", "canceled": "was canceled before it was done"}


def agent_finished_text(when: str, data: Mapping[str, Any], result: str) -> str:
    """An entry of the kind `agent_finished`. Words from a website can be in the reason and in the result, so both are
    quoted."""
    done = data["ended"] == "done"
    parts = [_how_it_ended(when, data)]
    if data["reason"]:
        parts.append(f"The reason:\n{quoted(data['reason'])}")
    if result:
        parts.append(f"{'Its result' if done else 'What it had until then'}:\n{quoted(result)}")
    elif data["left_out"]:
        parts.append(
            "Its result isn't here: it's too long, or the person who had you read it can't open it anymore. "
            "The people of the company find it in the agent's run."
        )
    elif done:
        parts.append("It gave no text back. If it saved files, the people of the company find them in its run.")
    return "\n".join(parts)


def agent_finished_line(when: str, data: Mapping[str, Any]) -> str:
    """The same entry, if there are too many to read all of them."""
    return f"{_how_it_ended(when, data)} The rest is left out here."


def left_out_text(left_out: int, all_new: int) -> str:
    return (
        f"Agents have given you {all_new} new results, more than you can read at once. {left_out} of them are left out "
        "here, beginning with the oldest. You haven't read those: say so if it matters. The people of the company find "
        "them in the agents' runs."
    )


def _how_it_ended(when: str, data: Mapping[str, Any]) -> str:
    agent = _cut(one_line(data["agent"]), 200).replace('"', "'")
    return f'{when}, the agent "{agent}", whose results you read, {_ENDED[data["ended"]]}.'


def reason_text(reason: str) -> str:
    """Why a run has failed. Like a result, this can hold a link to a file."""
    return _cut(_without_files(reason), MAX_REASON)


def result_text(outputs: Mapping[str, Any] | None, order: Sequence[str] = (), redacted: Collection[str] = ()) -> str:
    """What the steps of a run have given back, without the `redacted` values of its inputs, and in the `order` of the
    agent's steps, because the event has them by name. If it gets too long, the last steps stay: there, an agent mostly
    has what it was made for."""
    outputs = outputs or {}
    places = {name: place for place, name in enumerate(order)}
    outputs = dict(sorted(outputs.items(), key=lambda one: places.get(one[0], -1)))
    steps = _steps(_without_files(note_recorded_new_account_passwords(outputs, outputs)))
    # Before anything is cut, because nobody would find half of a value anymore.
    steps = json.loads(scrub_redacted_values_from_bytes(json.dumps(steps).encode(), redacted, json_document=True))
    parts = [_cut("\n".join(_outline(name, one)), MAX_STEP) for name, one in steps.items()]
    kept: deque[str] = deque()
    room = MAX_RESULT
    for part in reversed(parts):
        room -= len(part)
        if room < 0:
            kept.appendleft(f"(What the steps before that {_LEFT_OUT}")
            break
        kept.appendleft(part)
    # The text of a PDF can hold this character, and PostgreSQL can't.
    return "\n".join(kept).replace("\x00", "")


# "extracted_information" says once more what the steps say.
_NOT_A_STEP = {"extracted_information", "_interim_output_snapshot"}


def _steps(outputs: Mapping[str, Any]) -> dict[str, Any]:
    """What each step gave back, by its name. A step in a loop stands there with all its rounds, and once more beside
    the loop with only the last one."""
    left_out = _NOT_A_STEP.union(*map(_in_loop, outputs.values()))
    found = {name.removesuffix("_output"): _without_ours(one) for name, one in outputs.items() if name not in left_out}
    return {name: one for name, one in found.items() if not _empty(one)}


def _is_loop(value: Any) -> bool:
    """A list of rounds, and each round a list of steps."""
    return isinstance(value, list) and all(isinstance(steps, list) and all(map(_is_step, steps)) for steps in value)


def _is_step(value: Any) -> bool:
    if not isinstance(value, dict) or not value.keys() >= {"output_parameter", "output_value"}:
        return False
    parameter = value["output_parameter"]
    return parameter is None or (isinstance(parameter, dict) and isinstance(parameter.get("key"), str))


def _in_loop(value: Any) -> set[str]:
    steps = [one for steps in value for one in steps] if _is_loop(value) else []
    names = {one["output_parameter"]["key"] for one in steps if one["output_parameter"]}
    return names.union(*(_in_loop(one["output_value"]) for one in steps))


def _without_ours(value: Any) -> Any:
    """What a step gave back, without what Skyvern adds for itself, such as ids, links, and the calls of a model. None
    if the step didn't work, and {} if it did and there is nothing to tell."""
    # The code of a customer can give back the same names with other values.
    if _is_loop(value):
        return [_round(steps) for steps in value if steps]
    if not isinstance(value, dict):
        return value
    if value.keys() >= {"stop_reason", "tool_calls"}:  # an agent step
        return value.get("output")
    if value.keys() >= {"task_id", "status", "extracted_information"}:  # a step in the browser
        errors = value.get("errors")
        if isinstance(errors, list):
            errors = [
                f"{one.get('error_code')}: {one.get('reasoning')}" if isinstance(one, dict) else one for one in errors
            ]
        found = {"result": value["extracted_information"], "summary": value.get("summary"), "errors": errors}
        found = {name: one for name, one in found.items() if not _empty(one)}
        if not found:
            return {} if value["status"] == "completed" else None
        return found["result"] if found.keys() == {"result"} else found
    if value.keys() >= {"status_code", "response_body"} and isinstance(value["status_code"], int):  # a web request
        return value["response_body"] if 200 <= value["status_code"] < 300 else None
    if value.keys() >= {"error", "error_type"}:  # a web request without an answer, or a sheet that nobody could open
        return None
    if value.keys() >= {"workflow_run_id", "workflow_permanent_id", "status"}:  # an agent that this one started
        outputs = value.get("outputs")
        return _steps(outputs) if isinstance(outputs, dict) else outputs
    if value.keys() >= {"branch_taken", "evaluations"} or value == {"success": True}:  # which way it went, or a pause
        return {}
    if value.keys() == {"llm_response"}:  # a text that a model wrote
        return value["llm_response"]
    return value


def _round(steps: Sequence[Mapping[str, Any]]) -> dict[str, Any] | str:
    """One round of a loop: what it was for, if it goes through a list, and what each step in it gave back."""
    if steps[0]["output_parameter"] is None:
        return f"(What the rounds before that {_LEFT_OUT}"
    found = {
        one["output_parameter"]["key"].removesuffix("_output"): _without_ours(one["output_value"])
        for one in steps
        if one["output_parameter"]
    }
    found = {name: one for name, one in found.items() if one is None or not _empty(one)}
    return {"for": steps[0]["loop_value"], **found} if "loop_value" in steps[0] else found


_FILES = {"downloaded_files", "downloaded_file_urls", "downloaded_file_artifact_ids"}
_ONE_FILE = {"file_path", "file_name", "filename", "file_size", "size_bytes", "run_file"}
_ONE_FILE |= {"artifact_id", "artifact_uri", "artifact_url"}
_LINK = re.compile(r"(?i)(?:https?|s3|gs|azure|file)://[^\s\"'<>()]+")


def _without_files(value: Any) -> Any:
    """A link to a file opens it for everybody."""
    if isinstance(value, str):
        return _LINK.sub(_no_file, value)
    if isinstance(value, list):
        return [_without_files(one) for one in value]
    if not isinstance(value, dict):
        return value
    left_out = _FILES | _ONE_FILE if "file_path" in value else _FILES
    return {name: _without_files(one) for name, one in value.items() if name not in left_out}


def _no_file(link: re.Match[str]) -> str:
    return link[0] if redact_downloaded_files(link[0]) == link[0] else "(a link to a file)"


def _empty(value: Any) -> bool:
    return value is None or value == "" or value == {} or value == []


def _outline(name: str, value: Any) -> list[str]:
    """`name: value`. A long list gets a line for each entry, so that nobody has to count them."""
    if isinstance(value, dict) and any(isinstance(one, (dict, list)) and one for one in value.values()):
        return [f"{name}:", *(f"  {line}" for key, one in value.items() for line in _outline(key, one))]
    if isinstance(value, list) and any(isinstance(one, (dict, list)) for one in value):
        # A very long loop has a text in front of its last rounds, so nobody knows how many there were.
        count = "" if any(isinstance(one, str) for one in value) else f", {len(value)} in all"
        return [f"{name}{count}:", *(f"  {_cut(_line(one), 2_000)}" for one in value)]
    return [f"{name}: {_cut(_line(value).strip(), 4_000)}"]


def _line(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)


def _cut(text: str, room: int) -> str:
    if len(text) <= room:
        return text
    # A line break far from the end would take too much of a long line with it.
    line_break = text.rfind("\n", room - room // 10, room)
    return f"{text[: room if line_break == -1 else line_break]} … {_CUT}"

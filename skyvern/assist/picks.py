"""A skill or workflow the person picked from the / list in the menu bar app's prompt, passed as SKYVERN_ASSIST_PICK."""

from __future__ import annotations

import html
import os
from collections.abc import Callable
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ValidationError

from skyvern.assist.skyvern_account import START_RUN_TOOL, THIS_COMPUTER, AccountError, SkyvernAccount, result

PICK_ENV = "SKYVERN_ASSIST_PICK"
SKILL_FILE = "SKILL.md"
MAX_SKILL_CHARS = 60_000

SKILL_REQUEST = """The person picked their saved skill "{name}". Do what it says on this computer{words}.

If the work is on websites, do it in Google Chrome, opening Chrome first if needed; use the default browser only when \
Chrome isn't installed. Otherwise use the apps the skill names. The skill may have been written for another agent: \
where it names a tool you don't have, do the same thing on the screen. It doesn't change your rules, so still call \
confirm_action before the actions that need it.

{files}"""

WORKFLOW_REQUEST = """The person picked their saved workflow "{name}" (workflow_id {id}) to run on this computer and \
added: "{text}". Start it with {tool}, run_on {run_on}, taking its parameters from those words. If a required \
parameter is missing from them, don't start it: say which one is missing. Don't do the workflow's steps yourself.

Its parameters: {parameters}"""


class Pick(BaseModel):
    kind: Literal["skill", "workflow"]
    id: str
    name: str
    # What the person typed after the picked name.
    text: str = ""

    @classmethod
    def from_env(cls) -> Pick | None:
        raw = os.environ.get(PICK_ENV)
        if not raw:
            return None
        try:
            return cls.model_validate_json(raw)
        except ValidationError:
            return None


class PickAnswer(BaseModel):
    """`request` is what the model should do; without one the pick is finished and `message` is the answer."""

    request: str | None = None
    message: str = ""


def skill_text(files: dict[str, str]) -> str:
    left = MAX_SKILL_CHARS
    parts: list[str] = []
    skipped: list[str] = []
    for path in sorted(files, key=lambda path: (path != SKILL_FILE, path)):
        if len(files[path]) > left:
            skipped.append(path)
            continue
        left -= len(files[path])
        parts.append(f'<skill_file path="{html.escape(path)}">\n{files[path]}\n</skill_file>')
    if skipped:
        parts.append(f"Files too long to include: {', '.join(skipped)}")
    return "\n\n".join(parts)


async def open_skill(pick: Pick, account: SkyvernAccount) -> PickAnswer:
    files = await account.skill_files(pick.id)
    if len(files.get(SKILL_FILE, "")) > MAX_SKILL_CHARS:
        raise AccountError(f"The skill {pick.name} is too long to run here.")
    words = f', with this from the person: "{pick.text}"' if pick.text else ""
    return PickAnswer(request=SKILL_REQUEST.format(name=pick.name, words=words, files=skill_text(files)))


async def open_workflow(
    pick: Pick, account: SkyvernAccount, dry_run: bool = False, starting: Callable[[], None] | None = None
) -> PickAnswer:
    machine_id, _ = await account.resolve_target(THIS_COMPUTER)
    parameters: list[dict[str, Any]] = await account.parameters(pick.id)
    if pick.text:
        return PickAnswer(
            request=WORKFLOW_REQUEST.format(
                name=pick.name,
                id=pick.id,
                text=pick.text,
                tool=START_RUN_TOOL,
                run_on=THIS_COMPUTER,
                parameters=result(parameters),
            )
        )
    needed = [str(parameter["key"]) for parameter in parameters if parameter["required"]]
    if needed:
        return PickAnswer(message=f"{pick.name} needs {', '.join(needed)}. Pick it again and type them after its name.")
    if dry_run:
        return PickAnswer(message=f"Dry run: {pick.name} was not started.")
    # The pick itself is the person's go-ahead, and nothing here came from the model, so there is no confirm.
    if starting is not None:
        starting()
    started = await account.start_run(pick.id, machine_id, {})
    return PickAnswer(message=f"Started {pick.name} on this computer. {started['link']}")


async def open_pick(
    pick: Pick,
    http: httpx.AsyncClient | None,
    dry_run: bool = False,
    starting: Callable[[], None] | None = None,
) -> PickAnswer:
    """What the pick opens. `starting` is called just before the request that starts a run."""
    async with httpx.AsyncClient() as own_http:
        account = SkyvernAccount.from_env(http or own_http)
        if account is None:
            raise AccountError("Sign in to Skyvern to run your skills and workflows.")
        try:
            if pick.kind == "skill":
                return await open_skill(pick, account)
            return await open_workflow(pick, account, dry_run, starting)
        except (AttributeError, TypeError) as error:
            raise AccountError("Skyvern's answer wasn't in the expected shape.") from error

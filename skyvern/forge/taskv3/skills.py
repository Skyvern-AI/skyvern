from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import structlog

from skyvern.forge import app
from skyvern.forge.sdk.agents.skills import (
    LOAD_SKILL_DESCRIPTION,
    LOAD_SKILL_TOOL_NAME,
    READ_SKILL_RESOURCE_DESCRIPTION,
    READ_SKILL_RESOURCE_TOOL_NAME,
    SKILL_FILE,
    SKILL_LIST_HEADER,
    SkillLoadResult,
    SkillReadResult,
    SkillSession,
    is_refusal,
    render_skills_catalog,
)
from skyvern.forge.taskv3.loop import ToolResult, ToolSpec

LOG = structlog.get_logger()

TASK_V3_SKILLS_AGENT = "task_v3"
_TEXT = {"type": "string"}


class TaskV3Skills:
    def __init__(self, session: SkillSession) -> None:
        self._session = session
        # Records, because the model copies a label written beside the name into load_skill's name.
        # The first sentence says what the list is: with no origin given, the model takes it as picked for its task.
        self.list_text = (
            f"Skills saved for this account, for any of its tasks. {SKILL_LIST_HEADER}\n"
            f"{render_skills_catalog(session, records=True)}"
        )
        # What the model has read so far of the skills a person wrote or applied. The completion judge, the re-ask and the
        # terminate check read it as the customer's instructions, so page-derived text nobody has read stays out.
        self.loaded: list[str] = []
        self._mint: Callable[[str], str] = str
        self.tools = [
            ToolSpec(
                name=LOAD_SKILL_TOOL_NAME,
                description=LOAD_SKILL_DESCRIPTION,
                parameters={"type": "object", "properties": {"name": _TEXT}, "required": ["name"]},
                handler=self._load,
            ),
            ToolSpec(
                name=READ_SKILL_RESOURCE_TOOL_NAME,
                description=READ_SKILL_RESOURCE_DESCRIPTION,
                parameters={
                    "type": "object",
                    "properties": {"name": _TEXT, "path": _TEXT},
                    "required": ["name", "path"],
                },
                handler=self._read,
            ),
        ]

    def mint_urls(self, mint: Callable[[str], str]) -> None:
        self._mint = mint
        self.list_text = mint(self.list_text)
        # The loop sets up its URL resolver before the first turn, and only when a URL is already registered.
        for skill in self._session.loadable_skills():
            for file in skill.package.files:
                mint(file.content)

    async def _load(self, args: dict[str, Any]) -> ToolResult:
        name = str(args.get("name"))
        result = self._session.load(name)
        return self._result(name, result, result["body"] if "body" in result else "")

    async def _read(self, args: dict[str, Any]) -> ToolResult:
        # The model sometimes opens SKILL.md by path, and its instructions count however they were opened.
        if args.get("path") == SKILL_FILE:
            return await self._load(args)
        name = str(args.get("name"))
        result = self._session.read_resource(name, str(args.get("path")))
        return self._result(name, result, result["text"] if "text" in result else "")

    def _result(self, name: str, result: SkillLoadResult | SkillReadResult, text: str) -> ToolResult:
        # Minting registers the URLs, and the loop masks registered URLs in every tool result.
        text = self._mint(text)
        # Only SKILL.md instructs. A skill's other files are reference, which no check takes as the owner's word.
        if "body" in result and text not in self.loaded and self._session.person_approved(name):
            self.loaded.append(text)
        shown: dict[str, Any] = dict(result)
        if not is_refusal(result):
            shown["source"] = self._session.source(name)
        # An unknown name is a result, as in the agent step: an error here would cancel the page actions batched after.
        return ToolResult.ok(json.dumps(shown, ensure_ascii=False))


async def task_v3_skills(
    *, organization_id: str | None, workflow_permanent_id: str | None, workflow_run_id: str | None, task_id: str
) -> TaskV3Skills | None:
    if organization_id is None:
        return None
    try:
        skills = await app.AGENT_FUNCTION.agent_skills(
            organization_id=organization_id,
            workflow_permanent_id=workflow_permanent_id,
            agent=TASK_V3_SKILLS_AGENT,
            run_id=workflow_run_id or task_id,
        )
    except Exception:
        LOG.warning("Failed to list Task V3 skills", task_id=task_id, exc_info=True)
        return None
    # The organization can read v3's stored model requests, so a skill that belongs to everyone is never offered.
    skills = [skill for skill in skills if skill.owner != "everyone"]
    if not skills:
        return None
    return TaskV3Skills(
        SkillSession(
            skills,
            agent=TASK_V3_SKILLS_AGENT,
            organization_id=organization_id,
            workflow_permanent_id=workflow_permanent_id,
            workflow_run_id=workflow_run_id,
            task_id=task_id,
        )
    )

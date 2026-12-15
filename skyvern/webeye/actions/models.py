from __future__ import annotations

from collections.abc import Callable
from typing import Any

from openai.types.responses.response import Response as OpenAIResponse
from pydantic import BaseModel, ConfigDict, Field

from skyvern.config import settings
from skyvern.errors.errors import UserDefinedError
from skyvern.schemas.steps import AgentStepOutput, BrowserMetadata
from skyvern.services.run_cancellation import RunCancellation
from skyvern.utils.action_redaction import redact_action_for_log
from skyvern.webeye.actions.actions import Action, DecisiveAction
from skyvern.webeye.actions.responses import ActionResult
from skyvern.webeye.navigation import StartUrlSiteError
from skyvern.webeye.scraper.scraped_page import ScrapedPage


class DetailedAgentStepOutput(BaseModel):
    """
    Output of the agent step, this is not recorded in the database, only used for debugging in the Jupyter notebook.
    """

    scraped_page: ScrapedPage | None
    extract_action_prompt: str | None
    llm_response: dict[str, Any] | None
    actions: list[Action] | None
    action_results: list[ActionResult] | None
    actions_and_results: list[tuple[Action, list[ActionResult]]] | None
    step_exception: str | None = None
    cua_response: OpenAIResponse | None = None
    start_url_site_error: StartUrlSiteError | None = Field(default=None, exclude=True)
    revoked_site_action: Callable[[], tuple[str, int] | None] | None = Field(default=None, exclude=True)
    target_site_download_baseline: list[str] | None = Field(default=None, exclude=True)
    instruction_failure: bool = Field(default=False, exclude=True)
    # Set when the step stopped because its run was canceled or timed out under it.
    run_cancellation: RunCancellation | None = None

    model_config = ConfigDict(exclude=["scraped_page", "extract_action_prompt"])

    def __repr__(self) -> str:
        if settings.DEBUG_MODE:
            return f"DetailedAgentStepOutput({self._redacted_model_dump()})"
        else:
            return f"AgentStepOutput({self.to_agent_step_output().model_dump()})"

    def __str__(self) -> str:
        return self.__repr__()

    def _redacted_model_dump(self) -> dict[str, Any]:
        payload = self.model_dump()
        if self.actions is not None:
            payload["actions"] = [redact_action_for_log(action) for action in self.actions]
        if self.actions_and_results is not None:
            serialized_pairs = payload.get("actions_and_results") or []
            redacted_pairs = []
            for (action, _), (_, serialized_results) in zip(self.actions_and_results, serialized_pairs, strict=True):
                redacted_pairs.append((redact_action_for_log(action), serialized_results))
            payload["actions_and_results"] = redacted_pairs
        return payload

    def extract_errors(self) -> list[UserDefinedError]:
        errors = []
        if self.actions_and_results:
            for action, _action_results in self.actions_and_results:
                if action.errors and (isinstance(action, DecisiveAction) or action.terminal_user_errors):
                    errors.extend(action.errors)
        return errors

    def get_clean_detailed_output(self) -> DetailedAgentStepOutput:
        return DetailedAgentStepOutput(
            scraped_page=self.scraped_page,
            extract_action_prompt=self.extract_action_prompt,
            llm_response=self.llm_response,
            actions=self.actions,
            action_results=self.action_results,
            actions_and_results=None
            if self.actions_and_results is None
            else [(action, result) for action, result in self.actions_and_results if result],
            step_exception=self.step_exception,
            cua_response=self.cua_response,
            start_url_site_error=self.start_url_site_error,
            revoked_site_action=self.revoked_site_action,
            target_site_download_baseline=self.target_site_download_baseline,
            instruction_failure=self.instruction_failure,
            run_cancellation=self.run_cancellation,
        )

    def to_agent_step_output(self) -> AgentStepOutput:
        clean_output = self.get_clean_detailed_output()
        errors = clean_output.extract_errors()

        browser_metadata: BrowserMetadata | None = None
        if clean_output.scraped_page and clean_output.scraped_page.url:
            browser_metadata = BrowserMetadata(website_url=clean_output.scraped_page.url)

        output = AgentStepOutput(
            action_results=clean_output.action_results if clean_output.action_results else [],
            actions_and_results=(clean_output.actions_and_results if clean_output.actions_and_results else []),
            errors=errors,
            terminal_user_errors=bool(errors),
            browser_metadata=browser_metadata,
            step_exception=clean_output.step_exception,
            target_site_download_baseline=clean_output.target_site_download_baseline,
            instruction_failure=clean_output.instruction_failure,
        )
        if (evidence := self.start_url_site_error) and not output.blocks_target_site_error():
            output.start_url_site_failure_status = evidence.status if evidence.document_is_current() else None
        effect = output.last_browser_action()
        if effect and effect[0].step_id is not None and effect[0].action_order is not None:
            output.target_site_action = (effect[0].step_id, effect[0].action_order)
        if self.revoked_site_action and (revoked := self.revoked_site_action()):
            if effect is None or output.target_site_action == revoked:
                output.target_site_action = revoked
                output.target_site_failure_status = None
        return output

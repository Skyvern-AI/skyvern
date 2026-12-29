from __future__ import annotations

from fastapi import FastAPI

from skyvern.cli.commands._star_line import print_star_line_once
from skyvern.forge import app
from skyvern.forge.agent_functions import AgentFunction
from skyvern.forge.api_app import create_api_app
from skyvern.forge.sdk.schemas.tasks import TaskStatus
from skyvern.forge.sdk.workflow.models.workflow import WorkflowRun, WorkflowRunStatus


class LocalServerAgentFunction(AgentFunction):
    async def on_workflow_run_completed(
        self,
        organization_id: str,
        workflow_id: str,
        status: WorkflowRunStatus | None = None,
        workflow_run_id: str | None = None,
        workflow_run: WorkflowRun | None = None,
    ) -> None:
        # A run that another run started can complete while that other run still fails.
        if status == WorkflowRunStatus.completed and workflow_run and not workflow_run.parent_workflow_run_id:
            print_star_line_once()

    async def on_task_completed(self, *, organization_id: str, task_id: str, status: TaskStatus) -> None:
        print_star_line_once()


def create_local_api_app() -> FastAPI:
    api_app = create_api_app()
    # An additional module can bring hooks of its own, which must stay.
    if type(app.AGENT_FUNCTION) is AgentFunction:
        app.AGENT_FUNCTION = LocalServerAgentFunction()
    return api_app

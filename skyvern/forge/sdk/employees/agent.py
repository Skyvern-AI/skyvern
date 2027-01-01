"""The hidden agent through which an employee works. It has one step, an agent block."""

from __future__ import annotations

from typing import Any

from skyvern.exceptions import OrganizationNotFound
from skyvern.forge import app
from skyvern.forge.sdk.db.enums import WorkflowBuildSource
from skyvern.forge.sdk.employees.prompt import responsibilities_text
from skyvern.forge.sdk.employees.run import CASE_INPUT, EMPLOYEE_INPUT
from skyvern.forge.sdk.schemas.employees import StoredEmployee
from skyvern.forge.sdk.schemas.organizations import Organization
from skyvern.forge.sdk.workflow.models.agent_step_block import AgentStepBlock
from skyvern.forge.sdk.workflow.models.parameter import WorkflowParameterType
from skyvern.forge.sdk.workflow.models.workflow import Workflow
from skyvern.schemas.workflows import (
    BLOCK_IMAGE_FIELDS,
    AgentStepBlockYAML,
    WorkflowCreateYAMLRequest,
    WorkflowDefinitionYAML,
    WorkflowParameterYAML,
    WorkflowStatus,
)
from skyvern.utils.templating import literal_text

_ANSWER: dict[str, Any] = {
    "type": "object",
    "properties": {
        "outcome": {"type": "string", "enum": ["done", "nothing_to_do", "could_not"]},
        "said": {
            "type": "string",
            "description": "What you tell the person. They see nothing else that you write. One or two sentences, "
            "unless they asked for a text.",
        },
        "notes": {
            "type": "string",
            "description": "What you need to know when this case goes on. At most 1,000 characters. Empty if nothing.",
        },
    },
    "required": ["outcome", "said", "notes"],
}

_AGENT_FIELDS = (
    "title",
    "status",
    "webhook_callback_url",
    "extra_http_headers",
    "max_elapsed_time_minutes",
    "run_sequentially",
    "sequential_key",
)
_DEFINITION_FIELDS = ("workflow_system_prompt", "error_code_mapping", "retry_policy")
# A step's description and pictures are for people. No run reads them.
_STEP_FIELDS = (AgentStepBlockYAML.model_fields.keys() & AgentStepBlock.model_fields.keys()) - {
    "description",
    *BLOCK_IMAGE_FIELDS,
}


def tools_for(employee: StoredEmployee) -> list[str]:
    return ["web_search"]


def _agent(employee: StoredEmployee) -> WorkflowCreateYAMLRequest:
    return WorkflowCreateYAMLRequest(
        title=employee.name,
        status=WorkflowStatus.auto_generated,
        # Left out, each of these would keep what somebody saved in the agent editor.
        webhook_callback_url=None,
        extra_http_headers={},
        max_elapsed_time_minutes=None,
        run_sequentially=True,
        sequential_key=f"{{{{ {CASE_INPUT} }}}}",
        workflow_definition=WorkflowDefinitionYAML(
            parameters=[
                WorkflowParameterYAML(key=key, workflow_parameter_type=WorkflowParameterType.STRING)
                for key in (EMPLOYEE_INPUT, CASE_INPUT)
            ],
            blocks=[
                AgentStepBlockYAML(
                    label="employee",
                    # Left out, these too would keep what somebody saved in the agent editor.
                    notes=None,
                    trailing_notes=None,
                    prompt=literal_text(responsibilities_text(employee.responsibilities.lines)),
                    parameter_keys=[EMPLOYEE_INPUT, CASE_INPUT],
                    data_schema=_ANSWER,
                    max_turns=25,
                    tools=tools_for(employee),
                    model={"model_name": employee.model} if employee.model else None,
                )
            ],
        ),
    )


def _is_as_saved(agent: WorkflowCreateYAMLRequest, saved: Workflow) -> bool:
    """A saved version can be overwritten in place, so this looks at all that a run reads."""
    [step] = agent.workflow_definition.blocks
    saved_step = saved.workflow_definition.blocks[0] if len(saved.workflow_definition.blocks) == 1 else None
    return (
        isinstance(step, AgentStepBlockYAML)
        and isinstance(saved_step, AgentStepBlock)
        and [parameter.key for parameter in saved_step.parameters] == step.parameter_keys
        and all(getattr(saved_step, field) == getattr(step, field) for field in _STEP_FIELDS)
        and all(
            getattr(saved.workflow_definition, field) == getattr(agent.workflow_definition, field)
            for field in _DEFINITION_FIELDS
        )
        and all(getattr(saved, field) == getattr(agent, field) for field in _AGENT_FIELDS)
    )


async def _saved(employee: StoredEmployee) -> Workflow | None:
    """None before the start, and after somebody deleted it."""
    if employee.workflow_permanent_id is None:
        return None
    return await app.DATABASE.workflows.get_workflow_by_permanent_id(
        workflow_permanent_id=employee.workflow_permanent_id,
        organization_id=employee.organization_id,
        version=employee.workflow_version,
    )


async def organization_of(employee: StoredEmployee) -> Organization:
    organization = await app.DATABASE.organizations.get_organization(employee.organization_id)
    if organization is None:
        raise OrganizationNotFound(employee.organization_id)
    return organization


async def save_agent(employee: StoredEmployee) -> Workflow:
    """Write the agent as it must be today, unless the version that the runs use is like that already. Returns the
    version for the next run."""
    saved = await _saved(employee)
    if saved and _is_as_saved(_agent(employee), saved):
        return saved
    async with app.DATABASE.employees.locked_employee(employee) as newest:
        agent = _agent(newest)
        saved = await _saved(newest)
        if saved is None or not _is_as_saved(agent, saved):
            saved = await app.WORKFLOW_SERVICE.create_workflow_from_request(
                organization=await organization_of(newest),
                request=agent,
                # Also after somebody deleted the agent, because a month's credits are counted by this id.
                workflow_permanent_id=newest.workflow_permanent_id,
                resolved_title=agent.title,
                created_by=newest.created_by,
                edited_by=newest.created_by,
                build_source=WorkflowBuildSource.internal,
            )
        newest.workflow_permanent_id, newest.workflow_version = saved.workflow_permanent_id, saved.version
    return saved

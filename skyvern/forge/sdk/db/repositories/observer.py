from __future__ import annotations

import dataclasses
from bisect import bisect_left
from datetime import datetime
from typing import TYPE_CHECKING, Any, Callable

import structlog
from sqlalchemy import and_, delete, func, or_, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import aliased, undefer

from skyvern.constants import SCRUBBED_VALUE
from skyvern.forge import app
from skyvern.forge.failure_classifier import DIAGNOSABLE_FAILURE_STATUSES, has_classifier_primary, with_diagnostic_entry
from skyvern.forge.sdk.db._error_handling import db_operation
from skyvern.forge.sdk.db.base_alchemy_db import read_retry
from skyvern.forge.sdk.db.base_repository import BaseRepository
from skyvern.forge.sdk.db.datetime_utils import naive_utc_now
from skyvern.forge.sdk.db.exceptions import NotFoundError

if TYPE_CHECKING:
    from skyvern.forge.sdk.db.base_alchemy_db import _SessionFactory
    from skyvern.forge.sdk.executor.run_liveness import BlockOutcomeAuthority

from skyvern.forge.sdk.db.models import (
    RunExecutionLeaseModel,
    TaskModel,
    TaskV2Model,
    ThoughtModel,
    WorkflowRunBlockModel,
    WorkflowRunModel,
)
from skyvern.forge.sdk.db.protocols import TaskReader
from skyvern.forge.sdk.db.unstored_run_texts import recall, remember
from skyvern.forge.sdk.db.utils import (
    capped_jsonb_write,
    convert_to_task_v2,
    convert_to_workflow_run_block,
    downloaded_file_count_from_output,
    prefer_capped_columns,
    serialize_proxy_location,
    truncate_oversized_jsonb_value,
)
from skyvern.forge.sdk.schemas.task_v2 import TaskV2, TaskV2Status, Thought, ThoughtType
from skyvern.forge.sdk.schemas.workflow_runs import AgentStepToolCall, WorkflowRunBlock
from skyvern.forge.sdk.services.audit_events import record_run_cancel_audit
from skyvern.forge.sdk.services.request_principal import RequestPrincipal
from skyvern.forge.sdk.utils.sanitization import sanitize_postgres_text
from skyvern.schemas.runs import ProxyLocationInput, RunEngine, ScriptRunResponse
from skyvern.schemas.workflows import BlockStatus, BlockType
from skyvern.utils.run_data_scrub import (
    scrub_block_output,
    scrub_failure_category,
    scrub_run_json,
    scrub_run_text,
    stored_run_copy,
)

LOG = structlog.get_logger()


def _lease_authorizes_block(lease_row: Any, expected_owner: str, block_attempt_number: int | None) -> bool:
    # Attempt identity: an unset attempt on either side is attempt 1, so a same-process successor attempt's lease
    # cannot authorize the earlier attempt's row.
    return (
        lease_row is not None
        and lease_row.owner_id == expected_owner
        and (lease_row.attempt_number or 1) == (block_attempt_number or 1)
    )


@dataclasses.dataclass(frozen=True)
class BlockRow:
    """The columns of a block's row that say where in its run it ran and how it ended."""

    workflow_run_block_id: str
    parent_workflow_run_block_id: str | None
    block_workflow_run_id: str | None
    task_id: str | None
    label: str | None
    block_type: str
    status: str
    finish_reason: str | None
    failure_reason: str | None
    current_index: int | None
    created_at: datetime


def _block_row(*columns: Any) -> BlockRow:
    row = BlockRow(*columns)
    return dataclasses.replace(
        row,
        finish_reason=recall(row.task_id, row.workflow_run_block_id) or row.finish_reason,
        failure_reason=recall(row.workflow_run_block_id, row.failure_reason or "") or row.failure_reason,
    )


@dataclasses.dataclass(frozen=True)
class BlocksStartedBefore:
    own: BlockRow
    # Oldest first, without loops and conditions; `older_left_out` when the limit cut some off.
    earlier: list[BlockRow]
    older_left_out: bool
    # Each loop and condition that started before the task's block, and each block around one of these blocks, by id.
    containers: dict[str, BlockRow]
    # A block's tasks, oldest first, by the block's id. One that is tried again keeps its row, which names only the last.
    task_ids: dict[str, list[str]]


_CONTAINER_BLOCK_TYPES = (BlockType.FOR_LOOP.value, BlockType.WHILE_LOOP.value, BlockType.CONDITIONAL.value)


class ObserverRepository(BaseRepository):
    """Database operations for observer tasks (TaskV2), thoughts, and workflow run blocks."""

    def __init__(
        self,
        session_factory: _SessionFactory,
        debug_enabled: bool = False,
        is_retryable_error_fn: Callable[[SQLAlchemyError], bool] | None = None,
        task_reader: TaskReader | None = None,
    ) -> None:
        super().__init__(session_factory, debug_enabled, is_retryable_error_fn)
        self._task_reader = task_reader

    @read_retry()
    @db_operation("get_task_v2", log_errors=False)
    async def get_task_v2(self, task_v2_id: str, organization_id: str | None = None) -> TaskV2 | None:
        async with self.Session() as session:
            if task_v2 := (
                await session.scalars(
                    select(TaskV2Model)
                    .filter_by(observer_cruise_id=task_v2_id)
                    .filter_by(organization_id=organization_id)
                )
            ).first():
                return convert_to_task_v2(task_v2, debug_enabled=self.debug_enabled)
            return None

    @db_operation("delete_thoughts")
    async def delete_thoughts(self, task_v2_id: str, organization_id: str | None = None) -> None:
        async with self.Session() as session:
            stmt = delete(ThoughtModel).where(
                and_(
                    ThoughtModel.observer_cruise_id == task_v2_id,
                    ThoughtModel.organization_id == organization_id,
                )
            )
            await session.execute(stmt)
            await session.commit()

    @db_operation("get_task_v2_by_workflow_run_id")
    async def get_task_v2_by_workflow_run_id(
        self,
        workflow_run_id: str,
        organization_id: str | None = None,
    ) -> TaskV2 | None:
        async with self.Session() as session:
            if task_v2 := (
                await session.scalars(
                    select(TaskV2Model)
                    .filter_by(organization_id=organization_id)
                    .filter_by(workflow_run_id=workflow_run_id)
                )
            ).first():
                return convert_to_task_v2(task_v2, debug_enabled=self.debug_enabled)
            return None

    @db_operation("get_thought")
    async def get_thought(self, thought_id: str, organization_id: str | None = None) -> Thought | None:
        async with self.Session() as session:
            if thought := (
                await session.scalars(
                    select(ThoughtModel)
                    .filter_by(observer_thought_id=thought_id)
                    .filter_by(organization_id=organization_id)
                )
            ).first():
                return Thought.model_validate(thought)
            return None

    @db_operation("get_thoughts")
    async def get_thoughts(
        self,
        *,
        task_v2_id: str,
        thought_types: list[ThoughtType],
        organization_id: str,
    ) -> list[Thought]:
        async with self.Session() as session:
            query = (
                select(ThoughtModel)
                .filter_by(observer_cruise_id=task_v2_id)
                .filter_by(organization_id=organization_id)
                .order_by(ThoughtModel.created_at)
            )
            if thought_types:
                query = query.filter(ThoughtModel.observer_thought_type.in_(thought_types))
            thoughts = (await session.scalars(query)).all()
            return [Thought.model_validate(thought) for thought in thoughts]

    @db_operation("get_thought_cost_sum_by_workflow_run_id")
    async def get_thought_cost_sum_by_workflow_run_id(self, workflow_run_id: str, organization_id: str) -> float:
        """Sum `thought_cost` across all thoughts for the given workflow_run_id.

        Returns 0.0 for runs without task_v2 planning.
        """
        async with self.Session() as session:
            query = (
                select(func.coalesce(func.sum(ThoughtModel.thought_cost), 0))
                .where(ThoughtModel.workflow_run_id == workflow_run_id)
                .where(ThoughtModel.organization_id == organization_id)
            )
            total = (await session.execute(query)).scalar_one()
            return float(total)

    @db_operation("get_block_llm_cost_sum_by_workflow_run_id")
    async def get_block_llm_cost_sum_by_workflow_run_id(self, workflow_run_id: str, organization_id: str) -> float:
        """Sum `llm_cost` across all workflow_run_blocks for this workflow_run_id."""
        async with self.Session() as session:
            query = (
                select(func.coalesce(func.sum(WorkflowRunBlockModel.llm_cost), 0))
                .where(WorkflowRunBlockModel.workflow_run_id == workflow_run_id)
                .where(WorkflowRunBlockModel.organization_id == organization_id)
            )
            total = (await session.execute(query)).scalar_one()
            return float(total)

    @db_operation("get_block_llm_costs_by_workflow_run_id")
    async def get_block_llm_costs_by_workflow_run_id(
        self, workflow_run_id: str, organization_id: str
    ) -> dict[str, float]:
        """`llm_cost` of each workflow_run_block in this run that has one."""
        async with self.Session() as session:
            query = (
                select(WorkflowRunBlockModel.workflow_run_block_id, WorkflowRunBlockModel.llm_cost)
                .where(WorkflowRunBlockModel.workflow_run_id == workflow_run_id)
                .where(WorkflowRunBlockModel.organization_id == organization_id)
                .where(WorkflowRunBlockModel.llm_cost > 0)
            )
            return {block_id: float(cost) for block_id, cost in (await session.execute(query)).all()}

    @db_operation("increment_workflow_run_block_llm_cost")
    async def increment_workflow_run_block_llm_cost(
        self,
        workflow_run_block_id: str,
        organization_id: str,
        amount: float,
    ) -> None:
        """Atomically add `amount` to `workflow_run_blocks.llm_cost`.

        Single SQL UPDATE so concurrent writers don't lose increments.
        No-op for non-positive `amount`.
        """
        if amount <= 0:
            return
        async with self.Session() as session:
            stmt = (
                update(WorkflowRunBlockModel)
                .where(WorkflowRunBlockModel.workflow_run_block_id == workflow_run_block_id)
                .where(WorkflowRunBlockModel.organization_id == organization_id)
                .values(llm_cost=WorkflowRunBlockModel.llm_cost + amount)
            )
            result = await session.execute(stmt)
            await session.commit()
            if result.rowcount == 0:
                LOG.warning(
                    "Block LLM cost increment matched zero rows — cost dropped",
                    workflow_run_block_id=workflow_run_block_id,
                    organization_id=organization_id,
                    amount=amount,
                )

    @db_operation("update_workflow_run_block_tool_calls")
    async def update_workflow_run_block_tool_calls(
        self,
        workflow_run_block_id: str,
        organization_id: str | None,
        tool_calls: list[AgentStepToolCall],
    ) -> None:
        if not app.AGENT_FUNCTION.may_record_runs(organization_id):
            tool_calls = [call.model_copy(update={"arguments": SCRUBBED_VALUE, "block": None}) for call in tool_calls]
        stored = [call.model_dump(mode="json", exclude_none=True) for call in tool_calls]
        async with self.Session() as session:
            await session.execute(
                update(WorkflowRunBlockModel)
                .where(WorkflowRunBlockModel.workflow_run_block_id == workflow_run_block_id)
                .where(WorkflowRunBlockModel.organization_id == organization_id)
                .values(
                    tool_calls=truncate_oversized_jsonb_value(
                        stored, context={"workflow_run_block_id": workflow_run_block_id}
                    ),
                    # A display-only column; moving modified_at would change the block's reported duration.
                    modified_at=WorkflowRunBlockModel.modified_at,
                )
            )
            await session.commit()

    @db_operation("create_task_v2")
    async def create_task_v2(
        self,
        workflow_run_id: str | None = None,
        workflow_id: str | None = None,
        workflow_permanent_id: str | None = None,
        prompt: str | None = None,
        url: str | None = None,
        organization_id: str | None = None,
        proxy_location: ProxyLocationInput = None,
        totp_identifier: str | None = None,
        totp_verification_url: str | None = None,
        otp_request_id: str | None = None,
        webhook_callback_url: str | None = None,
        extracted_information_schema: dict | list | str | None = None,
        error_code_mapping: dict | None = None,
        workflow_system_prompt: str | None = None,
        model: dict[str, Any] | None = None,
        max_screenshot_scrolling_times: int | None = None,
        extra_http_headers: dict[str, str] | None = None,
        cdp_connect_headers: dict[str, str] | None = None,
        browser_address: str | None = None,
        run_with: str | None = None,
        parent_workflow_run_id: str | None = None,
    ) -> TaskV2:
        if isinstance(workflow_system_prompt, str):
            workflow_system_prompt = sanitize_postgres_text(workflow_system_prompt)
        unstored: dict[str, Any] = {}
        if parent_workflow_run_id is not None and not app.AGENT_FUNCTION.may_record_runs(organization_id):
            # A block of the parent run rendered these.
            unstored = {"prompt": prompt, "url": url, "workflow_system_prompt": workflow_system_prompt}
            prompt = stored_run_copy(prompt, organization_id=organization_id)
            workflow_system_prompt = stored_run_copy(workflow_system_prompt, organization_id=organization_id)
            url = None
        async with self.Session() as session:
            if workflow_run_id is not None:
                owner = (
                    await session.execute(
                        select(WorkflowRunModel.organization_id, WorkflowRunModel.otp_request_id).where(
                            WorkflowRunModel.workflow_run_id == workflow_run_id
                        )
                    )
                ).one_or_none()
                owner_organization_id = owner.organization_id if owner is not None else None
                owner_marker = owner.otp_request_id if owner is not None else None
                if owner_organization_id != organization_id and (
                    owner_marker is not None or otp_request_id is not None
                ):
                    raise ValueError("Strict task-v2 organization does not match its workflow-run owner")
                if owner_organization_id == organization_id and otp_request_id is None:
                    otp_request_id = owner_marker
                elif otp_request_id is not None and otp_request_id != owner_marker:
                    raise ValueError("Task-v2 OTP request marker does not match its workflow-run owner")
            new_task_v2 = TaskV2Model(
                workflow_run_id=workflow_run_id,
                workflow_id=workflow_id,
                workflow_permanent_id=workflow_permanent_id,
                prompt=prompt,
                url=url,
                proxy_location=serialize_proxy_location(proxy_location),
                totp_identifier=totp_identifier,
                totp_verification_url=totp_verification_url,
                otp_request_id=otp_request_id,
                webhook_callback_url=webhook_callback_url,
                extracted_information_schema=extracted_information_schema,
                error_code_mapping=error_code_mapping,
                workflow_system_prompt=workflow_system_prompt,
                organization_id=organization_id,
                model=model,
                max_screenshot_scrolling_times=max_screenshot_scrolling_times,
                extra_http_headers=extra_http_headers,
                cdp_connect_headers=cdp_connect_headers,
                browser_address=browser_address,
                run_with=run_with,
            )
            session.add(new_task_v2)
            await session.commit()
            await session.refresh(new_task_v2)
            if unstored:
                remember(new_task_v2.observer_cruise_id, new_task_v2.observer_cruise_id, unstored)
            return convert_to_task_v2(new_task_v2, debug_enabled=self.debug_enabled)

    @db_operation("create_thought")
    async def create_thought(
        self,
        task_v2_id: str,
        workflow_run_id: str | None = None,
        workflow_id: str | None = None,
        workflow_permanent_id: str | None = None,
        workflow_run_block_id: str | None = None,
        user_input: str | None = None,
        observation: str | None = None,
        thought: str | None = None,
        answer: str | None = None,
        thought_scenario: str | None = None,
        thought_type: str = ThoughtType.plan,
        output: dict[str, Any] | None = None,
        input_token_count: int | None = None,
        output_token_count: int | None = None,
        reasoning_token_count: int | None = None,
        cached_token_count: int | None = None,
        thought_cost: float | None = None,
        organization_id: str | None = None,
    ) -> Thought:
        user_input, observation, thought, answer, output = (
            stored_run_copy(text, organization_id=organization_id)
            for text in (user_input, observation, thought, answer, output)
        )
        async with self.Session() as session:
            new_thought = ThoughtModel(
                observer_cruise_id=task_v2_id,
                workflow_run_id=workflow_run_id,
                workflow_id=workflow_id,
                workflow_permanent_id=workflow_permanent_id,
                workflow_run_block_id=workflow_run_block_id,
                user_input=scrub_run_text(user_input, workflow_run_id),
                observation=scrub_run_text(observation, workflow_run_id),
                thought=scrub_run_text(thought, workflow_run_id),
                answer=scrub_run_text(answer, workflow_run_id),
                observer_thought_scenario=thought_scenario,
                observer_thought_type=thought_type,
                output=scrub_run_json(output, workflow_run_id),
                input_token_count=input_token_count,
                output_token_count=output_token_count,
                reasoning_token_count=reasoning_token_count,
                cached_token_count=cached_token_count,
                thought_cost=thought_cost,
                organization_id=organization_id,
            )
            session.add(new_thought)
            await session.commit()
            await session.refresh(new_thought)
            return Thought.model_validate(new_thought)

    @db_operation("update_thought")
    async def update_thought(
        self,
        thought_id: str,
        workflow_run_block_id: str | None = None,
        workflow_run_id: str | None = None,
        workflow_id: str | None = None,
        workflow_permanent_id: str | None = None,
        observation: str | None = None,
        thought: str | None = None,
        answer: str | None = None,
        output: dict[str, Any] | None = None,
        input_token_count: int | None = None,
        output_token_count: int | None = None,
        reasoning_token_count: int | None = None,
        cached_token_count: int | None = None,
        thought_cost: float | None = None,
        organization_id: str | None = None,
        last_llm_model: str | None = None,
    ) -> Thought:
        observation, thought, answer, output = (
            stored_run_copy(text, organization_id=organization_id) for text in (observation, thought, answer, output)
        )
        async with self.Session() as session:
            thought_obj = (
                await session.scalars(
                    select(ThoughtModel)
                    .filter_by(observer_thought_id=thought_id)
                    .filter_by(organization_id=organization_id)
                )
            ).first()
            if thought_obj:
                if workflow_run_block_id:
                    thought_obj.workflow_run_block_id = workflow_run_block_id
                if workflow_run_id:
                    thought_obj.workflow_run_id = workflow_run_id
                if workflow_id:
                    thought_obj.workflow_id = workflow_id
                if workflow_permanent_id:
                    thought_obj.workflow_permanent_id = workflow_permanent_id
                run_id = thought_obj.workflow_run_id
                if observation:
                    thought_obj.observation = scrub_run_text(observation, run_id)
                if thought:
                    thought_obj.thought = scrub_run_text(thought, run_id)
                if answer:
                    thought_obj.answer = scrub_run_text(answer, run_id)
                if output:
                    thought_obj.output = scrub_run_json(output, run_id)
                if input_token_count is not None:
                    thought_obj.input_token_count = input_token_count
                if output_token_count is not None:
                    thought_obj.output_token_count = output_token_count
                if reasoning_token_count is not None:
                    thought_obj.reasoning_token_count = reasoning_token_count
                if cached_token_count is not None:
                    thought_obj.cached_token_count = cached_token_count
                if thought_cost is not None:
                    thought_obj.thought_cost = thought_cost
                if last_llm_model is not None:
                    thought_obj.last_llm_model = last_llm_model
                await session.commit()
                await session.refresh(thought_obj)
                return Thought.model_validate(thought_obj)
            raise NotFoundError(f"Thought {thought_id}")

    @db_operation("update_task_v2_status_if_not_final")
    async def update_task_v2_status_if_not_final(
        self,
        task_v2_id: str,
        organization_id: str,
        status: TaskV2Status,
        *,
        failure_category: list[dict[str, Any]] | None = None,
        audit_actor: RequestPrincipal | None = None,
    ) -> bool:
        now = naive_utc_now()
        values: dict[str, Any] = {"status": status.value, "modified_at": now}
        if status.is_final():
            values["finished_at"] = func.coalesce(TaskV2Model.finished_at, now)
        if failure_category is not None:
            values["failure_category"] = scrub_failure_category(failure_category)
        async with self.Session() as session:
            result = await session.execute(
                update(TaskV2Model)
                .where(
                    TaskV2Model.observer_cruise_id == task_v2_id,
                    TaskV2Model.organization_id == organization_id,
                    TaskV2Model.status.in_([s.value for s in TaskV2Status if not s.is_final()]),
                )
                .values(**values)
                .returning(TaskV2Model.observer_cruise_id)
            )
            won = result.scalar_one_or_none() is not None
            await session.commit()
            if won and status == TaskV2Status.canceled and audit_actor is not None:
                await record_run_cancel_audit(audit_actor, organization_id, "task", task_v2_id)
            return won

    @db_operation("update_task_v2")
    async def update_task_v2(
        self,
        task_v2_id: str,
        status: TaskV2Status | None = None,
        workflow_run_id: str | None = None,
        workflow_id: str | None = None,
        workflow_permanent_id: str | None = None,
        url: str | None = None,
        prompt: str | None = None,
        summary: str | None = None,
        output: dict[str, Any] | None = None,
        organization_id: str | None = None,
        webhook_failure_reason: str | None = None,
        failure_category: list[dict[str, Any]] | None = None,
        *,
        keep_final_status: bool = False,
    ) -> TaskV2:
        async with self.Session() as session:
            query = (
                select(TaskV2Model).filter_by(observer_cruise_id=task_v2_id).filter_by(organization_id=organization_id)
            )
            if keep_final_status:
                query = query.with_for_update()
            task_v2 = (await session.scalars(query)).first()
            if task_v2:
                if keep_final_status and TaskV2Status(task_v2.status).is_final():
                    return convert_to_task_v2(task_v2, debug_enabled=self.debug_enabled)
                if status:
                    task_v2.status = status
                    if status == TaskV2Status.queued and task_v2.queued_at is None:
                        task_v2.queued_at = naive_utc_now()
                    if status == TaskV2Status.running and task_v2.started_at is None:
                        task_v2.started_at = naive_utc_now()
                    if status.is_final() and task_v2.finished_at is None:
                        task_v2.finished_at = naive_utc_now()
                if workflow_run_id:
                    task_v2.workflow_run_id = workflow_run_id
                if workflow_id:
                    task_v2.workflow_id = workflow_id
                if workflow_permanent_id:
                    task_v2.workflow_permanent_id = workflow_permanent_id
                if url:
                    task_v2.url = url
                if prompt:
                    task_v2.prompt = prompt
                if summary:
                    task_v2.summary = summary
                if output:
                    task_v2.output = output
                if webhook_failure_reason is not None:
                    task_v2.webhook_failure_reason = webhook_failure_reason
                if failure_category is not None:
                    task_v2.failure_category = scrub_failure_category(failure_category, task_v2.workflow_run_id)
                await session.commit()
                await session.refresh(task_v2)
                return convert_to_task_v2(task_v2, debug_enabled=self.debug_enabled)
            raise NotFoundError(f"TaskV2 {task_v2_id} not found")

    @db_operation("set_task_v2_final_failure_diagnostic")
    async def set_final_failure_diagnostic(
        self,
        task_v2_id: str,
        organization_id: str,
        workflow_run_id: str,
        entry: dict[str, Any],
        workflow_run_finished_at: datetime,
    ) -> TaskV2 | None:
        """Mirror the workflow run's diagnostic onto its failed task v2; None when the task v2 is not that run's
        failure, has no classifier primary, which the entry would otherwise become, or the run is no longer the
        execution that finished at ``workflow_run_finished_at``."""
        async with self.Session() as session:
            # Parent first, held shared to commit: a reset rewriting the run's finish waits for, or beats, this copy.
            run = (
                await session.scalars(
                    select(WorkflowRunModel.workflow_run_id)
                    .filter_by(workflow_run_id=workflow_run_id, organization_id=organization_id)
                    .where(WorkflowRunModel.finished_at == workflow_run_finished_at)
                    .where(WorkflowRunModel.status.in_(DIAGNOSABLE_FAILURE_STATUSES))
                    .with_for_update(read=True)
                )
            ).first()
            if run is None:
                return None
            task_v2 = (
                await session.scalars(
                    select(TaskV2Model)
                    .filter_by(
                        observer_cruise_id=task_v2_id, organization_id=organization_id, workflow_run_id=workflow_run_id
                    )
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).first()
            if (
                task_v2 is None
                or task_v2.status not in DIAGNOSABLE_FAILURE_STATUSES
                or not has_classifier_primary(task_v2.failure_category)
            ):
                return None
            task_v2.failure_category = scrub_failure_category(
                with_diagnostic_entry(task_v2.failure_category, entry), task_v2.workflow_run_id
            )
            await session.commit()
            await session.refresh(task_v2)
            return convert_to_task_v2(task_v2, debug_enabled=self.debug_enabled)

    @db_operation("create_workflow_run_block")
    async def create_workflow_run_block(
        self,
        workflow_run_id: str,
        parent_workflow_run_block_id: str | None = None,
        organization_id: str | None = None,
        task_id: str | None = None,
        label: str | None = None,
        block_type: BlockType | None = None,
        status: BlockStatus = BlockStatus.running,
        output: dict | list | str | None = None,
        continue_on_failure: bool = False,
        engine: RunEngine | None = None,
        current_value: str | None = None,
        current_index: int | None = None,
        ai_fallback_triggered: bool | None = None,
        attempt_number: int | None = None,
    ) -> WorkflowRunBlock:
        output_write = capped_jsonb_write(
            scrub_block_output(output, workflow_run_id),
            context={"workflow_run_id": workflow_run_id, "label": label, "block_type": block_type},
        )
        async with self.Session() as session:
            new_workflow_run_block = WorkflowRunBlockModel(
                workflow_run_id=workflow_run_id,
                parent_workflow_run_block_id=parent_workflow_run_block_id,
                organization_id=organization_id,
                task_id=task_id,
                label=label,
                block_type=block_type,
                status=status,
                output=output_write.value,
                capped_output=output_write.capped_value,
                continue_on_failure=continue_on_failure,
                engine=engine,
                current_value=scrub_run_text(
                    stored_run_copy(current_value, organization_id=organization_id), workflow_run_id
                ),
                current_index=current_index,
                attempt_number=attempt_number,
                script_run=ScriptRunResponse(ai_fallback_triggered=ai_fallback_triggered).model_dump(mode="json")
                if ai_fallback_triggered is not None
                else None,
            )
            session.add(new_workflow_run_block)
            await session.commit()
            await session.refresh(new_workflow_run_block)

        task = None
        if task_id:
            if self._task_reader is None:
                raise RuntimeError("task_reader dependency not set")
            task = await self._task_reader.get_task(task_id, organization_id=organization_id)
        return convert_to_workflow_run_block(new_workflow_run_block, task=task)

    @db_operation("delete_workflow_run_blocks")
    async def delete_workflow_run_blocks(self, workflow_run_id: str, organization_id: str | None = None) -> None:
        async with self.Session() as session:
            stmt = delete(WorkflowRunBlockModel).where(
                and_(
                    WorkflowRunBlockModel.workflow_run_id == workflow_run_id,
                    WorkflowRunBlockModel.organization_id == organization_id,
                )
            )
            await session.execute(stmt)
            await session.commit()

    @db_operation("update_workflow_run_block")
    async def update_workflow_run_block(
        self,
        workflow_run_block_id: str,
        organization_id: str | None = None,
        status: BlockStatus | None = None,
        output: dict | list | str | None = None,
        failure_reason: str | None = None,
        final_url: str | None = None,
        finish_reason: str | None = None,
        task_id: str | None = None,
        loop_values: list | None = None,
        current_value: str | None = None,
        current_index: int | None = None,
        recipients: list[str] | None = None,
        attachments: list[str] | None = None,
        subject: str | None = None,
        body: str | None = None,
        prompt: str | None = None,
        wait_sec: int | None = None,
        description: str | None = None,
        block_workflow_run_id: str | None = None,
        engine: str | None = None,
        # HTTP request block parameters
        http_request_method: str | None = None,
        http_request_url: str | None = None,
        http_request_headers: dict[str, str] | None = None,
        http_request_body: dict[str, Any] | None = None,
        http_request_parameters: dict[str, Any] | None = None,
        http_request_timeout: int | None = None,
        http_request_follow_redirects: bool | None = None,
        ai_fallback_triggered: bool | None = None,
        # block-level error codes (e.g. ["FILE_PARSER_ERROR"])
        error_codes: list[str] | None = None,
        # human interaction block
        instructions: str | None = None,
        positive_descriptor: str | None = None,
        negative_descriptor: str | None = None,
        # conditional block
        executed_branch_id: str | None = None,
        executed_branch_expression: str | None = None,
        executed_branch_result: bool | None = None,
        executed_branch_next_block: str | None = None,
        outcome_authority_for_run: Callable[[str], BlockOutcomeAuthority | None] | None = None,
        short_failure_reason: str | None = None,
    ) -> WorkflowRunBlock:
        # Read before truncation: the jsonb storage guard strips downloaded_files from
        # oversized payloads, which would zero out an otherwise-real count.
        derived_downloaded_file_count = downloaded_file_count_from_output(output)
        full_finish_reason = finish_reason
        keeps_texts = app.AGENT_FUNCTION.may_record_runs(organization_id)
        if not keeps_texts:
            final_url = None
            finish_reason = finish_reason and SCRUBBED_VALUE
            loop_values = recipients = attachments = None
            current_value = current_value and SCRUBBED_VALUE
            subject = subject and SCRUBBED_VALUE
            body = body and SCRUBBED_VALUE
            prompt = prompt and SCRUBBED_VALUE
            description = description and SCRUBBED_VALUE
            http_request_url = http_request_url and SCRUBBED_VALUE
            http_request_headers = http_request_body = http_request_parameters = None
            executed_branch_expression = executed_branch_expression and SCRUBBED_VALUE
        # Scrubbed before the session opens: the write below holds the block and lease row locks.
        output_write = None
        if output or failure_reason or loop_values is not None or current_value is not None or prompt:
            async with self.Session() as session:
                run_id = (
                    await session.scalars(
                        select(WorkflowRunBlockModel.workflow_run_id)
                        .filter_by(workflow_run_block_id=workflow_run_block_id)
                        .filter_by(organization_id=organization_id)
                    )
                ).first()
            if output:
                output_write = capped_jsonb_write(
                    scrub_block_output(output, run_id),
                    context={"workflow_run_block_id": workflow_run_block_id},
                )
            failure_reason = scrub_run_text(failure_reason, run_id)
            short_failure_reason = scrub_run_text(short_failure_reason, run_id)
            loop_values = scrub_run_json(loop_values, run_id)
            current_value = scrub_run_text(current_value, run_id)
            prompt = scrub_run_text(prompt, run_id)
        async with self.Session() as session:
            block_query = (
                select(WorkflowRunBlockModel)
                .filter_by(workflow_run_block_id=workflow_run_block_id)
                .filter_by(organization_id=organization_id)
            )
            expected_owner: str | None = None
            attempt_superseded = False
            lease_row = None
            target = None
            if outcome_authority_for_run is not None:
                target = (
                    await session.execute(
                        select(WorkflowRunBlockModel.workflow_run_id, WorkflowRunBlockModel.attempt_number)
                        .filter_by(workflow_run_block_id=workflow_run_block_id)
                        .filter_by(organization_id=organization_id)
                    )
                ).one_or_none()
                authority = outcome_authority_for_run(target.workflow_run_id) if target is not None else None
                if authority is not None:
                    # A row belongs to one attempt; a registration for another attempt (even one still acquiring
                    # its lease) is a successor, so the older row is fenced off.
                    attempt_superseded = (authority.attempt_number or 1) != (target.attempt_number or 1)
                    if not attempt_superseded and authority.lease_acquired:
                        expected_owner = authority.owner_id
                        # Lease row first, then block row: a reaper claim (lease UPDATE) waits for this write to
                        # commit, and a later cleanup cascade waits on the block row and then skips the final status.
                        lease_row = (
                            await session.execute(
                                select(RunExecutionLeaseModel.owner_id, RunExecutionLeaseModel.attempt_number)
                                .where(RunExecutionLeaseModel.run_id == target.workflow_run_id)
                                .with_for_update(read=True)
                            )
                        ).one_or_none()
                        block_query = block_query.with_for_update()
            workflow_run_block = (await session.scalars(block_query)).first()
            if outcome_authority_for_run is not None and target is not None:
                # Re-resolve after the lock waits with no await before the commit's flush: another attempt may have
                # registered while this write waited, before its lease acquisition reached the row.
                current = outcome_authority_for_run(target.workflow_run_id)
                attempt_superseded = attempt_superseded or (
                    current is not None and (current.attempt_number or 1) != (target.attempt_number or 1)
                )
            refused = workflow_run_block is not None and (
                attempt_superseded
                or (
                    expected_owner is not None
                    and not _lease_authorizes_block(lease_row, expected_owner, workflow_run_block.attempt_number)
                )
            )
            if refused and workflow_run_block is not None:
                LOG.info(
                    "Refused a block outcome write from an execution that no longer owns the run",
                    workflow_run_block_id=workflow_run_block_id,
                    workflow_run_id=workflow_run_block.workflow_run_id,
                    block_attempt_number=workflow_run_block.attempt_number,
                )
            elif workflow_run_block:
                if status:
                    workflow_run_block.status = status
                if output_write is not None:
                    workflow_run_block.output = output_write.value
                    workflow_run_block.capped_output = output_write.capped_value
                if task_id:
                    workflow_run_block.task_id = task_id
                if failure_reason:
                    workflow_run_block.failure_reason = failure_reason
                    if short_failure_reason:
                        # Stands for this text of this row only: a reason that the row gets later is read whole.
                        remember(workflow_run_block_id, failure_reason, short_failure_reason)
                if final_url:
                    workflow_run_block.final_url = final_url
                if finish_reason is not None:
                    # "" explicitly clears a stale reason from a prior attempt on the same row.
                    workflow_run_block.finish_reason = finish_reason or None
                    if not keeps_texts:
                        remember(workflow_run_block.task_id, workflow_run_block_id, full_finish_reason)
                # Use `is not None` instead of truthiness checks so that falsy
                # values like current_index=0, empty loop_values=[], or
                # current_value="" are correctly persisted. Without this,
                # the first loop iteration (index 0) loses its metadata.
                if loop_values is not None:
                    workflow_run_block.loop_values = loop_values
                if current_value is not None:
                    workflow_run_block.current_value = current_value
                if current_index is not None:
                    workflow_run_block.current_index = current_index
                if recipients:
                    workflow_run_block.recipients = recipients
                if attachments:
                    workflow_run_block.attachments = attachments
                if subject:
                    workflow_run_block.subject = subject
                if body:
                    workflow_run_block.body = body
                if prompt:
                    workflow_run_block.prompt = prompt
                if wait_sec:
                    workflow_run_block.wait_sec = wait_sec
                if description:
                    workflow_run_block.description = description
                if block_workflow_run_id:
                    workflow_run_block.block_workflow_run_id = block_workflow_run_id
                if engine:
                    workflow_run_block.engine = engine
                # HTTP request block fields
                if http_request_method:
                    workflow_run_block.http_request_method = http_request_method
                if http_request_url:
                    workflow_run_block.http_request_url = http_request_url
                if http_request_headers:
                    workflow_run_block.http_request_headers = http_request_headers
                if http_request_body:
                    workflow_run_block.http_request_body = http_request_body
                if http_request_parameters:
                    workflow_run_block.http_request_parameters = http_request_parameters
                if http_request_timeout:
                    workflow_run_block.http_request_timeout = http_request_timeout
                if http_request_follow_redirects is not None:
                    workflow_run_block.http_request_follow_redirects = http_request_follow_redirects
                if ai_fallback_triggered is not None:
                    workflow_run_block.script_run = ScriptRunResponse(
                        ai_fallback_triggered=ai_fallback_triggered
                    ).model_dump(mode="json")
                if error_codes is not None:
                    workflow_run_block.error_codes = error_codes
                # human interaction block fields
                if instructions:
                    workflow_run_block.instructions = instructions
                if positive_descriptor:
                    workflow_run_block.positive_descriptor = positive_descriptor
                if negative_descriptor:
                    workflow_run_block.negative_descriptor = negative_descriptor
                # conditional block fields
                if executed_branch_id:
                    workflow_run_block.executed_branch_id = executed_branch_id
                if executed_branch_expression is not None:
                    workflow_run_block.executed_branch_expression = executed_branch_expression
                if executed_branch_result is not None:
                    workflow_run_block.executed_branch_result = executed_branch_result
                if executed_branch_next_block is not None:
                    workflow_run_block.executed_branch_next_block = executed_branch_next_block
                # Count derives from the output; rewrite it whenever output is written
                # (a non-download output clears a stale count). Falsy output leaves it.
                if output:
                    workflow_run_block.downloaded_file_count = derived_downloaded_file_count
                await session.commit()
                await session.refresh(workflow_run_block)
            else:
                raise NotFoundError(f"WorkflowRunBlock {workflow_run_block_id} not found")
        task = None
        task_id = workflow_run_block.task_id
        if task_id:
            if self._task_reader is None:
                raise RuntimeError("task_reader dependency not set")
            task = await self._task_reader.get_task(task_id, organization_id=workflow_run_block.organization_id)
        return convert_to_workflow_run_block(workflow_run_block, task=task)

    @db_operation("bulk_update_workflow_run_blocks_by_workflow_run_id")
    async def bulk_update_workflow_run_blocks_by_workflow_run_id(
        self,
        workflow_run_id: str,
        new_status: str,
        only_if_status_in: list[str],
        failure_reason: str | None = None,
        organization_id: str | None = None,
        attempt_number: int | None = None,
    ) -> int:
        if not only_if_status_in:
            return 0

        async with self.Session() as session:
            update_values: dict[str, Any] = {"status": new_status}
            if failure_reason is not None:
                update_values["failure_reason"] = scrub_run_text(failure_reason, workflow_run_id)

            stmt = update(WorkflowRunBlockModel).where(WorkflowRunBlockModel.workflow_run_id == workflow_run_id)
            # No index leads with workflow_run_id; the run lookup index is (organization_id, workflow_run_id).
            # An unknown organization still has to match every block of the run, so None adds no predicate
            # rather than the `IS NULL` a filter_by would generate.
            if organization_id is not None:
                stmt = stmt.where(WorkflowRunBlockModel.organization_id == organization_id)
            if attempt_number is not None:
                stmt = stmt.where(
                    or_(
                        WorkflowRunBlockModel.attempt_number == attempt_number,
                        WorkflowRunBlockModel.attempt_number.is_(None),
                    )
                )
            stmt = stmt.where(WorkflowRunBlockModel.status.in_(only_if_status_in)).values(**update_values)
            result = await session.execute(stmt)
            await session.commit()
            return result.rowcount or 0

    @db_operation("get_workflow_run_block")
    async def get_workflow_run_block(
        self,
        workflow_run_block_id: str,
        organization_id: str | None = None,
    ) -> WorkflowRunBlock:
        async with self.Session() as session:
            workflow_run_block = (
                await session.scalars(
                    select(WorkflowRunBlockModel)
                    .filter_by(workflow_run_block_id=workflow_run_block_id)
                    .filter_by(organization_id=organization_id)
                )
            ).first()
            if workflow_run_block:
                task = None
                task_id = workflow_run_block.task_id
                if task_id:
                    if self._task_reader is None:
                        raise RuntimeError("task_reader dependency not set")
                    task = await self._task_reader.get_task(task_id, organization_id=organization_id)
                return convert_to_workflow_run_block(workflow_run_block, task=task)
            raise NotFoundError(f"WorkflowRunBlock {workflow_run_block_id} not found")

    @db_operation("get_workflow_run_block_by_task_id")
    async def get_workflow_run_block_by_task_id(
        self,
        task_id: str,
        organization_id: str | None = None,
    ) -> WorkflowRunBlock:
        async with self.Session() as session:
            workflow_run_block = (
                await session.scalars(
                    select(WorkflowRunBlockModel).filter_by(task_id=task_id).filter_by(organization_id=organization_id)
                )
            ).first()
            if workflow_run_block:
                task = None
                task_id = workflow_run_block.task_id
                if task_id:
                    if self._task_reader is None:
                        raise RuntimeError("task_reader dependency not set")
                    task = await self._task_reader.get_task(task_id, organization_id=organization_id)
                return convert_to_workflow_run_block(workflow_run_block, task=task)
            raise NotFoundError(f"WorkflowRunBlock not found by {task_id}")

    @db_operation("get_workflow_run_block_engine_by_task_id")
    async def get_workflow_run_block_engine_by_task_id(
        self,
        task_id: str,
        organization_id: str | None = None,
    ) -> RunEngine | None:
        """The block row's resolved engine only — no task hydration, one indexed point read."""
        async with self.Session() as session:
            engine = (
                await session.scalars(
                    select(WorkflowRunBlockModel.engine)
                    .filter_by(task_id=task_id)
                    .filter_by(organization_id=organization_id)
                )
            ).first()
            return RunEngine(engine) if engine else None

    @db_operation("get_blocks_started_before_task")
    async def get_blocks_started_before_task(
        self, task_id: str, organization_id: str, limit: int
    ) -> BlocksStartedBefore | None:
        """The task's block and the newest `limit` blocks that the same attempt of its run started before it. None when
        no block has the task."""
        block = WorkflowRunBlockModel
        columns = [getattr(block, field.name) for field in dataclasses.fields(BlockRow)]
        async with self.Session() as session:
            own = (
                await session.execute(
                    select(*columns, block.workflow_run_id, block.attempt_number)
                    .where(block.task_id == task_id, block.organization_id == organization_id)
                    .limit(1)
                )
            ).first()
            if own is None:
                return None
            newest = (
                await session.execute(
                    select(*columns)
                    .where(
                        block.organization_id == organization_id,
                        block.workflow_run_id == own.workflow_run_id,
                        func.coalesce(block.attempt_number, 1) == (own.attempt_number or 1),
                        block.created_at < own.created_at,
                    )
                    .order_by(block.created_at.desc())
                    .limit(limit + 1)
                )
            ).all()
            own_row = _block_row(*own[: len(columns)])
            started = [_block_row(*row) for row in reversed(newest[:limit])]
            containers = {row.workflow_run_block_id: row for row in started if row.block_type in _CONTAINER_BLOCK_TYPES}
            earlier = [row for row in started if row.workflow_run_block_id not in containers]
            level = [own_row, *started]
            while parent_ids := {row.parent_workflow_run_block_id for row in level} - {None, *containers}:
                rows = await session.execute(
                    select(*columns).where(
                        block.organization_id == organization_id, block.workflow_run_block_id.in_(parent_ids)
                    )
                )
                level = [_block_row(*row) for row in rows]
                containers.update({row.workflow_run_block_id: row for row in level})
            oldest = next(iter(started), own_row)
            tasks = (
                await session.execute(
                    select(TaskModel.task_id, TaskModel.created_at)
                    .where(
                        TaskModel.organization_id == organization_id,
                        TaskModel.workflow_run_id == own.workflow_run_id,
                        or_(TaskModel.attempt_number.is_(None), TaskModel.attempt_number == (own.attempt_number or 1)),
                        # The AI fallback of a code block makes its task before its row.
                        or_(TaskModel.created_at >= oldest.created_at, TaskModel.task_id == oldest.task_id),
                    )
                    .order_by(TaskModel.created_at)
                )
            ).all()
        run_task_ids, made_at = [made.task_id for made in tasks], [made.created_at for made in tasks]
        place = {made_id: at for at, made_id in enumerate(run_task_ids)}
        task_ids: dict[str, list[str]] = {}
        taken: set[str] = set()
        # Newest first: an agent step makes its task when it first acts, after those of blocks that ran inside it.
        for row in (own_row, *reversed(earlier)):
            if (last := place.get(row.task_id or "")) is not None:
                first = min(last, bisect_left(made_at, row.created_at))
                tries = [made_id for made_id in run_task_ids[first : last + 1] if made_id not in taken]
                taken.update(tries)
                task_ids[row.workflow_run_block_id] = tries
        return BlocksStartedBefore(own_row, earlier, len(newest) > limit, containers, task_ids)

    @db_operation("set_workflow_run_block_engine_by_task_id")
    async def set_workflow_run_block_engine_by_task_id(
        self,
        task_id: str,
        engine: RunEngine,
        organization_id: str | None = None,
    ) -> bool:
        async with self.Session() as session:
            result = await session.execute(
                update(WorkflowRunBlockModel)
                .where(WorkflowRunBlockModel.task_id == task_id)
                .where(WorkflowRunBlockModel.organization_id == organization_id)
                .values(engine=engine.value)
            )
            await session.commit()
            return result.rowcount > 0

    @db_operation("workflow_run_has_block_on_engine")
    async def workflow_run_has_block_on_engine(
        self,
        workflow_run_id: str,
        engine: RunEngine,
        organization_id: str | None = None,
    ) -> bool:
        async with self.Session() as session:
            found = (
                await session.scalars(
                    select(WorkflowRunBlockModel.workflow_run_block_id)
                    .filter_by(workflow_run_id=workflow_run_id)
                    .filter_by(organization_id=organization_id)
                    .filter_by(engine=engine.value)
                    .limit(1)
                )
            ).first()
            return found is not None

    @db_operation("get_child_workflow_run_ids")
    async def get_child_workflow_run_ids(self, workflow_run_id: str, organization_id: str) -> set[str]:
        async with self.Session() as session:
            rows = await session.scalars(
                select(WorkflowRunBlockModel.block_workflow_run_id).where(
                    WorkflowRunBlockModel.workflow_run_id == workflow_run_id,
                    WorkflowRunBlockModel.organization_id == organization_id,
                    WorkflowRunBlockModel.block_workflow_run_id.is_not(None),
                )
            )
            return {run_id for run_id in rows if run_id is not None}

    @db_operation("get_completed_workflow_run_block_labels")
    async def get_completed_workflow_run_block_labels(self, workflow_run_id: str, organization_id: str) -> set[str]:
        async with self.Session() as session:
            rows = await session.scalars(
                select(WorkflowRunBlockModel.label)
                .distinct()
                .where(
                    WorkflowRunBlockModel.workflow_run_id == workflow_run_id,
                    WorkflowRunBlockModel.organization_id == organization_id,
                    WorkflowRunBlockModel.status == BlockStatus.completed.value,
                )
            )
            return {label for label in rows if label is not None}

    @db_operation("get_workflow_run_blocks")
    async def get_workflow_run_blocks(
        self,
        workflow_run_id: str,
        organization_id: str | None = None,
        prefer_capped: bool = False,
        with_tool_calls: bool = False,
    ) -> list[WorkflowRunBlock]:
        async with self.Session() as session:
            if prefer_capped:
                table = WorkflowRunBlockModel.__table__
                capped = (
                    select(*prefer_capped_columns(table, raw="output", capped="capped_output"))
                    .where(table.c.workflow_run_id == workflow_run_id)
                    .where(table.c.organization_id == organization_id)
                    .subquery()
                )
                capped_block = aliased(WorkflowRunBlockModel, capped, adapt_on_names=True)
                query = select(capped_block).order_by(capped_block.created_at.desc())
                if with_tool_calls:
                    query = query.options(undefer(capped_block.tool_calls))
            else:
                query = (
                    select(WorkflowRunBlockModel)
                    .filter_by(workflow_run_id=workflow_run_id)
                    .filter_by(organization_id=organization_id)
                    .order_by(WorkflowRunBlockModel.created_at.desc())
                )
                if with_tool_calls:
                    query = query.options(undefer(WorkflowRunBlockModel.tool_calls))
            workflow_run_blocks = (await session.scalars(query)).all()
            if self._task_reader is None:
                raise RuntimeError("task_reader dependency not set")
            tasks = await self._task_reader.get_tasks_by_workflow_run_id(workflow_run_id)
            tasks_dict = {task.task_id: task for task in tasks}
            return [
                convert_to_workflow_run_block(workflow_run_block, task=tasks_dict.get(workflow_run_block.task_id))
                for workflow_run_block in workflow_run_blocks
            ]

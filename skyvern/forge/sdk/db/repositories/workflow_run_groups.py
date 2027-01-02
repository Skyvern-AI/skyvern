from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any, Literal

from sqlalchemy import ColumnElement, String, and_, cast, delete, exists, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.expression import Exists

from skyvern.constants import SCRUBBED_VALUE
from skyvern.exceptions import GroupAccountsRanSinceReview, WorkflowChangedSinceReview
from skyvern.forge.sdk.core.signing_secrets import SigningScope, stored_digests
from skyvern.forge.sdk.db._error_handling import db_operation
from skyvern.forge.sdk.db.base_repository import BaseRepository
from skyvern.forge.sdk.db.datetime_utils import naive_utc_now
from skyvern.forge.sdk.db.id import generate_workflow_run_id
from skyvern.forge.sdk.db.models import (
    StepModel,
    TaskModel,
    WorkflowModel,
    WorkflowRunGroupItemModel,
    WorkflowRunGroupModel,
    WorkflowRunGroupProgressSubscriptionModel,
)
from skyvern.forge.sdk.services.request_principal import (
    AuthKind,
    get_request_principal,
    key_requester_id,
    scoped_api_key_actor_id,
    trigger_owner_id,
)
from skyvern.forge.sdk.workflow.models.workflow import EMBER_TEST_WORKFLOW_CREATOR
from skyvern.schemas.workflow_run_groups import (
    DEFAULT_MAX_CONCURRENCY,
    IN_FLIGHT_ITEM_STATES,
    SCRUBBED_SUBMISSION_KEY_PREFIX,
    ClaimedWorkflowRunGroupItem,
    ProgressArmResult,
    ProgressDelivery,
    ResumeRefusal,
    WorkflowRunGroup,
    WorkflowRunGroupItem,
    WorkflowRunGroupItemState,
    WorkflowRunGroupStatus,
)

FlipResult = Literal["dispatched", "canceled", "lost"]
_FINAL_ITEM_STATES = [state.value for state in WorkflowRunGroupItemState if state.is_final()]
_SCRUBBED_KEY_DOMAIN = b"skyvern.workflow_run_group_scrubbed_submission_key.v1\0"
MAX_PROGRESS_DELIVERY_FAILURES = 5


def scrubbed_submission_keys(submission_key: str) -> list[str]:
    """Every value that may replace this key, the one to store now first."""
    # Keyed so a scrubbed row cannot be matched to a guessed account name, yet a replay of the raw key still finds it.
    digests = stored_digests(SigningScope.shared, _SCRUBBED_KEY_DOMAIN + submission_key.encode())
    return [f"{SCRUBBED_SUBMISSION_KEY_PREFIX}{digest}" for digest in digests]


async def _latest_group_ids_by_item_key(
    session: AsyncSession,
    organization_id: str,
    workflow_permanent_id: str,
    submission_key_prefix: str,
    item_keys: Sequence[str],
) -> dict[str, str]:
    """The latest group of each item key, newest group first."""
    ranked = (
        select(
            WorkflowRunGroupItemModel.item_key,
            WorkflowRunGroupItemModel.workflow_run_group_id,
            WorkflowRunGroupItemModel.created_at,
            func.row_number()
            .over(
                partition_by=WorkflowRunGroupItemModel.item_key,
                order_by=WorkflowRunGroupItemModel.created_at.desc(),
            )
            .label("recency"),
        )
        .join(
            WorkflowRunGroupModel,
            WorkflowRunGroupModel.workflow_run_group_id == WorkflowRunGroupItemModel.workflow_run_group_id,
        )
        .where(
            WorkflowRunGroupModel.organization_id == organization_id,
            WorkflowRunGroupModel.workflow_permanent_id == workflow_permanent_id,
            WorkflowRunGroupModel.submission_key.startswith(submission_key_prefix, autoescape=True),
            WorkflowRunGroupItemModel.item_key.in_(item_keys),
        )
        .subquery()
    )
    rows = await session.execute(
        select(ranked.c.item_key, ranked.c.workflow_run_group_id)
        .where(ranked.c.recency == 1)
        .order_by(ranked.c.created_at.desc())
    )
    return {item_key: group_id for item_key, group_id in rows}


def _is_postgres(session: AsyncSession) -> bool:
    bind = session.get_bind()
    return bind is None or bind.dialect.name in {"postgresql", "postgres"}


async def _latest_version_id(session: AsyncSession, organization_id: str, workflow_permanent_id: str) -> str | None:
    return await session.scalar(
        select(WorkflowModel.workflow_id)
        .where(WorkflowModel.workflow_permanent_id == workflow_permanent_id)
        .where(WorkflowModel.organization_id == organization_id)
        .where(WorkflowModel.deleted_at.is_(None))
        .where(
            or_(
                WorkflowModel.created_by.is_(None),
                WorkflowModel.created_by != EMBER_TEST_WORKFLOW_CREATOR,
            )
        )
        .order_by(WorkflowModel.version.desc())
        .limit(1)
    )


def _has_item_in(states: Sequence[str]) -> Exists:
    return (
        exists()
        .where(WorkflowRunGroupItemModel.workflow_run_group_id == WorkflowRunGroupModel.workflow_run_group_id)
        .where(WorkflowRunGroupItemModel.state.in_(states))
    )


def _is_delivery(delivery: ProgressDelivery) -> ColumnElement[bool]:
    subscription = WorkflowRunGroupProgressSubscriptionModel
    return and_(
        subscription.organization_id == delivery.organization_id,
        subscription.consumer_key == delivery.consumer_key,
        subscription.workflow_run_group_id == delivery.workflow_run_group_id,
        subscription.arm_id == delivery.arm_id,
        subscription.claim_token == delivery.claim_token,
    )


async def _lock_repeat_check(session: AsyncSession, organization_id: str, workflow_permanent_id: str) -> None:
    # The repeat check spans every version, so approvals serialize per workflow. An advisory lock rather than
    # every version's row, which bulk writers lock in their own order and could deadlock against.
    if not _is_postgres(session):
        return
    lock_key = f"workflow_run_group_repeat:{organization_id}:{workflow_permanent_id}"
    await session.execute(select(func.pg_advisory_xact_lock(func.hashtext(lock_key))))


class WorkflowRunGroupsRepository(BaseRepository):
    # Item parameters are cleared on every transition out of pending/dispatching; the child run holds its own copy.
    # Every state transition first touches the group row, so transitions of one group serialize on its row lock.
    async def _lock_group(
        self, session: AsyncSession, workflow_run_group_id: str, organization_id: str | None = None
    ) -> WorkflowRunGroupModel | None:
        statement = update(WorkflowRunGroupModel).where(
            WorkflowRunGroupModel.workflow_run_group_id == workflow_run_group_id
        )
        if organization_id is not None:
            statement = statement.where(WorkflowRunGroupModel.organization_id == organization_id)
        return (
            await session.scalars(statement.values(modified_at=naive_utc_now()).returning(WorkflowRunGroupModel))
        ).first()

    @db_operation(
        "create_workflow_run_group",
        expected_errors=(IntegrityError, WorkflowChangedSinceReview, GroupAccountsRanSinceReview),
    )
    async def create_group(
        self,
        *,
        organization_id: str,
        workflow_permanent_id: str,
        requested_version: int | None,
        workflow_id: str,
        submission_key: str,
        input_fingerprint: str,
        items: Sequence[tuple[str, dict[str, Any]]],
        expected_workflow_modified_at: datetime | None = None,
        expected_latest_groups: tuple[str, Mapping[str, str | None]] | None = None,
        max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
    ) -> WorkflowRunGroup:
        async with self.Session() as session:
            if expected_latest_groups is not None:
                await _lock_repeat_check(session, organization_id, workflow_permanent_id)
            # Locks the row in-place edits lock, so an edit either lands before this check or sees this group.
            modified_at = await session.scalar(
                select(WorkflowModel.modified_at).where(WorkflowModel.workflow_id == workflow_id).with_for_update()
            )
            if expected_workflow_modified_at is not None and modified_at != expected_workflow_modified_at:
                raise WorkflowChangedSinceReview(workflow_id)
            if expected_latest_groups is not None:
                # A new version is a new row, so the reviewed row's lock cannot see it; recheck it is still latest.
                if await _latest_version_id(session, organization_id, workflow_permanent_id) != workflow_id:
                    raise WorkflowChangedSinceReview(workflow_id)
                key_prefix, expected = expected_latest_groups
                latest = await _latest_group_ids_by_item_key(
                    session,
                    organization_id,
                    workflow_permanent_id,
                    key_prefix,
                    list({*(key for key, _ in items), *expected}),
                )
                if changed := sorted(key for key, group_id in latest.items() if expected.get(key) != group_id):
                    raise GroupAccountsRanSinceReview(changed)
            principal = get_request_principal()
            group = WorkflowRunGroupModel(
                organization_id=organization_id,
                workflow_permanent_id=workflow_permanent_id,
                requested_version=requested_version,
                workflow_id=workflow_id,
                submission_key=submission_key,
                input_fingerprint=input_fingerprint,
                max_concurrency=max_concurrency,
                status=WorkflowRunGroupStatus.active.value,
                created_by=trigger_owner_id(principal, organization_id),
                requested_by=(
                    scoped_api_key_actor_id(principal.api_key_token_id)
                    if principal is not None
                    and principal.api_key_access_mode == "scoped"
                    and principal.api_key_token_id is not None
                    else key_requester_id(principal, organization_id)
                    if principal is not None and principal.auth_kind == AuthKind.member_api_key
                    else None
                ),
            )
            session.add(group)
            await session.flush()
            for position, (item_key, parameters) in enumerate(items):
                session.add(
                    WorkflowRunGroupItemModel(
                        workflow_run_group_id=group.workflow_run_group_id,
                        position=position,
                        item_key=item_key,
                        parameters=parameters,
                        workflow_run_id=generate_workflow_run_id(),
                        state=WorkflowRunGroupItemState.pending.value,
                        dispatch_attempts=0,
                    )
                )
            await session.flush()
            created = WorkflowRunGroup.model_validate(group)
            await session.commit()
            return created

    @db_operation("get_workflow_run_group")
    async def get_group(
        self, workflow_run_group_id: str, organization_id: str | None = None
    ) -> WorkflowRunGroup | None:
        query = select(WorkflowRunGroupModel).where(
            WorkflowRunGroupModel.workflow_run_group_id == workflow_run_group_id
        )
        if organization_id is not None:
            query = query.where(WorkflowRunGroupModel.organization_id == organization_id)
        async with self.Session() as session:
            group = (await session.scalars(query)).first()
            return WorkflowRunGroup.model_validate(group) if group else None

    @db_operation("get_workflow_run_group_by_submission_key")
    async def get_group_by_submission_key(self, organization_id: str, submission_key: str) -> WorkflowRunGroup | None:
        async with self.Session() as session:
            group = (
                await session.scalars(
                    select(WorkflowRunGroupModel)
                    .where(WorkflowRunGroupModel.organization_id == organization_id)
                    .where(WorkflowRunGroupModel.submission_key == submission_key)
                )
            ).first()
            return WorkflowRunGroup.model_validate(group) if group else None

    @db_operation("get_latest_group_ids_by_item_key")
    async def get_latest_group_ids_by_item_key(
        self, organization_id: str, workflow_permanent_id: str, submission_key_prefix: str, item_keys: Sequence[str]
    ) -> dict[str, str]:
        async with self.Session() as session:
            return await _latest_group_ids_by_item_key(
                session, organization_id, workflow_permanent_id, submission_key_prefix, item_keys
            )

    @db_operation("get_workflow_run_groups_by_submission_keys")
    async def get_groups_by_submission_keys(
        self, organization_id: str, submission_keys: Sequence[str]
    ) -> dict[str, WorkflowRunGroup]:
        async with self.Session() as session:
            groups = await session.scalars(
                select(WorkflowRunGroupModel)
                .where(WorkflowRunGroupModel.organization_id == organization_id)
                .where(WorkflowRunGroupModel.submission_key.in_(submission_keys))
            )
            return {group.submission_key: WorkflowRunGroup.model_validate(group) for group in groups}

    @db_operation("scrub_workflow_run_group_keys")
    async def scrub_keys(self, organization_id: str, workflow_run_group_ids: Sequence[str]) -> int:
        """Replace the caller's submission and item keys; returns the groups scrubbed.

        Item parameters are left alone: a pending or dispatching item still needs them to run, and every other state
        has already cleared them.
        """
        async with self.Session() as session:
            groups = (
                await session.scalars(
                    select(WorkflowRunGroupModel)
                    .where(WorkflowRunGroupModel.organization_id == organization_id)
                    .where(WorkflowRunGroupModel.workflow_run_group_id.in_(workflow_run_group_ids))
                    .where(~WorkflowRunGroupModel.submission_key.startswith(SCRUBBED_SUBMISSION_KEY_PREFIX))
                )
            ).all()
            if not groups:
                return 0
            for group in groups:
                group.submission_key = scrubbed_submission_keys(group.submission_key)[0]
            await session.execute(
                update(WorkflowRunGroupItemModel)
                .where(WorkflowRunGroupItemModel.workflow_run_group_id.in_([g.workflow_run_group_id for g in groups]))
                .values(item_key=f"{SCRUBBED_VALUE}-" + cast(WorkflowRunGroupItemModel.position, String))
            )
            await session.commit()
            return len(groups)

    @db_operation("get_workflow_run_group_items")
    async def get_items(self, workflow_run_group_id: str) -> list[WorkflowRunGroupItem]:
        async with self.Session() as session:
            items = (
                await session.scalars(
                    select(WorkflowRunGroupItemModel)
                    .where(WorkflowRunGroupItemModel.workflow_run_group_id == workflow_run_group_id)
                    .order_by(WorkflowRunGroupItemModel.position)
                )
            ).all()
            return [WorkflowRunGroupItem.model_validate(item) for item in items]

    @db_operation("get_workflow_run_group_item_by_workflow_run_id")
    async def get_item_by_workflow_run_id(self, workflow_run_id: str) -> WorkflowRunGroupItem | None:
        async with self.Session() as session:
            item = (
                await session.scalars(
                    select(WorkflowRunGroupItemModel).where(
                        WorkflowRunGroupItemModel.workflow_run_id == workflow_run_id
                    )
                )
            ).first()
            return WorkflowRunGroupItem.model_validate(item) if item else None

    @db_operation("list_unfinished_workflow_run_groups")
    async def list_unfinished_groups(self, limit: int) -> list[tuple[str, str]]:
        columns = select(WorkflowRunGroupModel.workflow_run_group_id, WorkflowRunGroupModel.organization_id)
        running = columns.where(
            WorkflowRunGroupModel.status.in_(
                [WorkflowRunGroupStatus.active.value, WorkflowRunGroupStatus.cancel_requested.value]
            )
        )
        # A held group needs recovery only while a row is in flight or once no row is left to start.
        held = columns.where(WorkflowRunGroupModel.status == WorkflowRunGroupStatus.paused.value).where(
            or_(
                _has_item_in([state.value for state in IN_FLIGHT_ITEM_STATES]),
                ~_has_item_in([WorkflowRunGroupItemState.pending.value]),
            )
        )
        async with self.Session() as session:
            rows = [
                *(await session.execute(running.order_by(WorkflowRunGroupModel.modified_at).limit(limit))).all(),
                *(await session.execute(held.order_by(WorkflowRunGroupModel.modified_at).limit(limit))).all(),
            ]
            return [(group_id, organization_id) for group_id, organization_id in rows]

    @db_operation("claim_next_workflow_run_group_item")
    async def claim_next_item(
        self, workflow_run_group_id: str, dispatch_token: str
    ) -> ClaimedWorkflowRunGroupItem | None:
        async with self.Session() as session:
            group = await self._lock_group(session, workflow_run_group_id)
            if group is None or group.status != WorkflowRunGroupStatus.active.value:
                await session.commit()
                return None
            workflow_id = group.workflow_id
            in_flight = await session.scalar(
                select(func.count())
                .select_from(WorkflowRunGroupItemModel)
                .where(WorkflowRunGroupItemModel.workflow_run_group_id == workflow_run_group_id)
                .where(WorkflowRunGroupItemModel.state.in_([state.value for state in IN_FLIGHT_ITEM_STATES]))
            )
            next_position = None
            if (in_flight or 0) < (group.max_concurrency or DEFAULT_MAX_CONCURRENCY):
                next_position = await session.scalar(
                    select(func.min(WorkflowRunGroupItemModel.position))
                    .where(WorkflowRunGroupItemModel.workflow_run_group_id == workflow_run_group_id)
                    .where(WorkflowRunGroupItemModel.state == WorkflowRunGroupItemState.pending.value)
                )
            if next_position is None:
                await session.commit()
                return None
            claimed = await session.scalar(
                update(WorkflowRunGroupItemModel)
                .where(WorkflowRunGroupItemModel.workflow_run_group_id == workflow_run_group_id)
                .where(WorkflowRunGroupItemModel.position == next_position)
                .where(WorkflowRunGroupItemModel.state == WorkflowRunGroupItemState.pending.value)
                .values(
                    state=WorkflowRunGroupItemState.dispatching.value,
                    dispatch_token=dispatch_token,
                    claimed_at=naive_utc_now(),
                    dispatch_attempts=WorkflowRunGroupItemModel.dispatch_attempts + 1,
                )
                .returning(WorkflowRunGroupItemModel)
            )
            result = (
                ClaimedWorkflowRunGroupItem(WorkflowRunGroupItem.model_validate(claimed), workflow_id)
                if claimed
                else None
            )
            await session.commit()
            return result

    @db_operation("reclaim_stale_workflow_run_group_item")
    async def reclaim_stale_item(
        self,
        workflow_run_group_id: str,
        position: int,
        *,
        dispatch_token: str,
        stale_before: datetime,
    ) -> ClaimedWorkflowRunGroupItem | None:
        async with self.Session() as session:
            group = await self._lock_group(session, workflow_run_group_id)
            if group is None:
                await session.commit()
                return None
            workflow_id = group.workflow_id
            reclaimed = await session.scalar(
                update(WorkflowRunGroupItemModel)
                .where(WorkflowRunGroupItemModel.workflow_run_group_id == workflow_run_group_id)
                .where(WorkflowRunGroupItemModel.position == position)
                .where(WorkflowRunGroupItemModel.state == WorkflowRunGroupItemState.dispatching.value)
                .where(WorkflowRunGroupItemModel.claimed_at < stale_before)
                .values(
                    dispatch_token=dispatch_token,
                    claimed_at=naive_utc_now(),
                    dispatch_attempts=WorkflowRunGroupItemModel.dispatch_attempts + 1,
                )
                .returning(WorkflowRunGroupItemModel)
            )
            result = (
                ClaimedWorkflowRunGroupItem(WorkflowRunGroupItem.model_validate(reclaimed), workflow_id)
                if reclaimed
                else None
            )
            await session.commit()
            return result

    @db_operation("flip_workflow_run_group_item_to_dispatched")
    async def flip_to_dispatched(self, workflow_run_group_id: str, position: int, dispatch_token: str) -> FlipResult:
        async with self.Session() as session:
            group = await self._lock_group(session, workflow_run_group_id)
            item = (
                await session.scalars(
                    select(WorkflowRunGroupItemModel)
                    .where(WorkflowRunGroupItemModel.workflow_run_group_id == workflow_run_group_id)
                    .where(WorkflowRunGroupItemModel.position == position)
                )
            ).first()
            if (
                item is None
                or item.state != WorkflowRunGroupItemState.dispatching.value
                or item.dispatch_token != dispatch_token
            ):
                await session.commit()
                return "lost"
            result: FlipResult = "dispatched"
            item.parameters = {}
            if group is None or group.status == WorkflowRunGroupStatus.cancel_requested.value:
                result = "canceled"
                item.state = WorkflowRunGroupItemState.canceled.value
            else:
                item.state = WorkflowRunGroupItemState.dispatched.value
                item.claimed_at = naive_utc_now()
            await session.commit()
            return result

    @db_operation("finish_workflow_run_group_item")
    async def finish_item(
        self,
        workflow_run_group_id: str,
        position: int,
        *,
        state: WorkflowRunGroupItemState,
        from_states: Sequence[WorkflowRunGroupItemState],
        dispatch_token: str | None = None,
        failure_reason: str | None = None,
    ) -> bool:
        async with self.Session() as session:
            await self._lock_group(session, workflow_run_group_id)
            statement = (
                update(WorkflowRunGroupItemModel)
                .where(WorkflowRunGroupItemModel.workflow_run_group_id == workflow_run_group_id)
                .where(WorkflowRunGroupItemModel.position == position)
                .where(WorkflowRunGroupItemModel.state.in_([from_state.value for from_state in from_states]))
            )
            if dispatch_token is not None:
                statement = statement.where(WorkflowRunGroupItemModel.dispatch_token == dispatch_token)
            values: dict[str, str | dict[str, Any]] = {"state": state.value, "parameters": {}}
            if failure_reason is not None:
                values["failure_reason"] = failure_reason
            updated = await session.scalar(statement.values(**values).returning(WorkflowRunGroupItemModel.position))
            await session.commit()
            return updated is not None

    @db_operation("finish_workflow_run_group_items_done")
    async def finish_in_flight_items_done(self, workflow_run_group_id: str, positions: Sequence[int]) -> None:
        in_flight_states = [state.value for state in IN_FLIGHT_ITEM_STATES]
        async with self.Session() as session:
            # Reconciles fired by the same burst of terminals skip the group lock once another one has finished these.
            still_in_flight = (
                await session.scalars(
                    select(WorkflowRunGroupItemModel.position)
                    .where(WorkflowRunGroupItemModel.workflow_run_group_id == workflow_run_group_id)
                    .where(WorkflowRunGroupItemModel.position.in_(positions))
                    .where(WorkflowRunGroupItemModel.state.in_(in_flight_states))
                )
            ).all()
            if not still_in_flight:
                return
            await self._lock_group(session, workflow_run_group_id)
            await session.execute(
                update(WorkflowRunGroupItemModel)
                .where(WorkflowRunGroupItemModel.workflow_run_group_id == workflow_run_group_id)
                .where(WorkflowRunGroupItemModel.position.in_(still_in_flight))
                .where(WorkflowRunGroupItemModel.state.in_(in_flight_states))
                .values(state=WorkflowRunGroupItemState.done.value, parameters={})
            )
            await session.commit()

    @db_operation("request_workflow_run_group_cancel")
    async def request_cancel(self, workflow_run_group_id: str, organization_id: str) -> WorkflowRunGroup | None:
        async with self.Session() as session:
            group = await self._lock_group(session, workflow_run_group_id, organization_id)
            if group is None:
                await session.commit()
                return None
            if group.status in (WorkflowRunGroupStatus.active.value, WorkflowRunGroupStatus.paused.value):
                group.status = WorkflowRunGroupStatus.cancel_requested.value
                await session.execute(
                    update(WorkflowRunGroupItemModel)
                    .where(WorkflowRunGroupItemModel.workflow_run_group_id == workflow_run_group_id)
                    .where(WorkflowRunGroupItemModel.state == WorkflowRunGroupItemState.pending.value)
                    .values(state=WorkflowRunGroupItemState.canceled.value, parameters={})
                )
            await session.flush()
            result = WorkflowRunGroup.model_validate(group)
            await session.commit()
            return result

    @db_operation("hold_workflow_run_group")
    async def hold_group(self, workflow_run_group_id: str, organization_id: str) -> WorkflowRunGroup | None:
        async with self.Session() as session:
            group = await self._lock_group(session, workflow_run_group_id, organization_id)
            if group is None:
                return None
            if group.status == WorkflowRunGroupStatus.active.value:
                group.status = WorkflowRunGroupStatus.paused.value
            await session.flush()
            result = WorkflowRunGroup.model_validate(group)
            await session.commit()
            return result

    @db_operation("resume_workflow_run_group")
    async def resume_group(
        self,
        workflow_run_group_id: str,
        organization_id: str,
        *,
        workflow_id: str,
        expected_workflow_modified_at: datetime,
    ) -> ResumeRefusal | None:
        """Run inside the workflow's version_write_transaction, so no save lands between the checks and the write.
        A refusal rolls back that whole transaction, so it writes nothing."""
        async with self.Session() as session:
            refusal = await self._check_resume(
                session, workflow_run_group_id, organization_id, workflow_id, expected_workflow_modified_at
            )
            if refusal is None:
                await session.commit()
            else:
                await session.rollback()
            return refusal

    async def _check_resume(
        self,
        session: AsyncSession,
        workflow_run_group_id: str,
        organization_id: str,
        workflow_id: str,
        expected_workflow_modified_at: datetime,
    ) -> ResumeRefusal | None:
        group = await self._lock_group(session, workflow_run_group_id, organization_id)
        if group is None:
            return "not_found"
        if group.status != WorkflowRunGroupStatus.paused.value:
            return "not_paused"
        # A row claimed before the resume dispatches on the version it was claimed under.
        if workflow_id != group.workflow_id and await session.scalar(
            select(func.count())
            .select_from(WorkflowRunGroupItemModel)
            .where(WorkflowRunGroupItemModel.workflow_run_group_id == workflow_run_group_id)
            .where(WorkflowRunGroupItemModel.state.in_([state.value for state in IN_FLIGHT_ITEM_STATES]))
        ):
            return "rows_in_flight"
        reviewed_modified_at = await session.scalar(
            select(WorkflowModel.modified_at)
            .where(WorkflowModel.workflow_id == workflow_id)
            .where(WorkflowModel.organization_id == organization_id)
            .where(WorkflowModel.workflow_permanent_id == group.workflow_permanent_id)
            .with_for_update()
        )
        if reviewed_modified_at is None or reviewed_modified_at != expected_workflow_modified_at:
            return "workflow_changed"
        if await _latest_version_id(session, organization_id, group.workflow_permanent_id) != workflow_id:
            return "not_latest_version"
        group.workflow_id = workflow_id
        group.status = WorkflowRunGroupStatus.active.value
        return None

    @db_operation("arm_workflow_run_group_progress")
    async def arm_progress(
        self,
        organization_id: str,
        consumer_key: str,
        workflow_run_group_id: str,
        after_more_final: int | None,
        initiated_by_user_id: str | None,
        initiated_by_api_key_id: str | None = None,
    ) -> ProgressArmResult | None:
        """after_more_final=None arms for the group finishing. Only armed and replaced write anything."""
        async with self.Session() as session:
            group = await self._lock_group(session, workflow_run_group_id, organization_id)
            if group is None:
                return None
            total, final = (
                await session.execute(
                    select(
                        func.count(),
                        func.count().filter(WorkflowRunGroupItemModel.state.in_(_FINAL_ITEM_STATES)),
                    ).where(WorkflowRunGroupItemModel.workflow_run_group_id == workflow_run_group_id)
                )
            ).one()
            if group.status == WorkflowRunGroupStatus.finished.value or final >= total:
                return ProgressArmResult(outcome="already_finished", arm_id=None, final_count=final, total_count=total)
            if after_more_final is not None and not 1 <= after_more_final <= total - final:
                return ProgressArmResult(outcome="out_of_range", arm_id=None, final_count=final, total_count=total)
            arm_id = uuid.uuid4().hex
            target = None if after_more_final is None else final + after_more_final
            # Locked so an ack or a failure delete committing meanwhile cannot leave the replace updating no row.
            subscription = await session.get(
                WorkflowRunGroupProgressSubscriptionModel,
                (organization_id, consumer_key, workflow_run_group_id),
                with_for_update=True,
            )
            if subscription is None:
                session.add(
                    WorkflowRunGroupProgressSubscriptionModel(
                        organization_id=organization_id,
                        consumer_key=consumer_key,
                        workflow_run_group_id=workflow_run_group_id,
                        arm_id=arm_id,
                        initiated_by_user_id=initiated_by_user_id,
                        initiated_by_api_key_id=initiated_by_api_key_id,
                        target_final_count=target,
                    )
                )
            else:
                subscription.arm_id = arm_id
                subscription.initiated_by_user_id = initiated_by_user_id
                subscription.initiated_by_api_key_id = initiated_by_api_key_id
                subscription.target_final_count = target
                subscription.claim_token = None
                subscription.claim_expires_at = None
                subscription.failure_count = 0
            await session.commit()
            return ProgressArmResult(
                outcome="armed" if subscription is None else "replaced",
                arm_id=arm_id,
                final_count=final,
                total_count=total,
            )

    @db_operation("claim_due_workflow_run_group_progress")
    async def claim_due_progress(self, limit: int, lease: timedelta) -> list[ProgressDelivery]:
        subscription = WorkflowRunGroupProgressSubscriptionModel
        now = naive_utc_now()
        claimable = or_(subscription.claim_token.is_(None), subscription.claim_expires_at < now)
        final_count = (
            select(func.count())
            .select_from(WorkflowRunGroupItemModel)
            .where(WorkflowRunGroupItemModel.workflow_run_group_id == subscription.workflow_run_group_id)
            .where(WorkflowRunGroupItemModel.state.in_(_FINAL_ITEM_STATES))
            .scalar_subquery()
        )
        async with self.Session() as session:
            due = (
                await session.execute(
                    select(
                        subscription.organization_id,
                        subscription.consumer_key,
                        subscription.workflow_run_group_id,
                        subscription.arm_id,
                        subscription.initiated_by_user_id,
                        subscription.initiated_by_api_key_id,
                        subscription.target_final_count,
                        subscription.failure_count,
                    )
                    .join(
                        WorkflowRunGroupModel,
                        WorkflowRunGroupModel.workflow_run_group_id == subscription.workflow_run_group_id,
                    )
                    .where(claimable)
                    .where(
                        or_(
                            WorkflowRunGroupModel.status == WorkflowRunGroupStatus.finished.value,
                            subscription.target_final_count <= final_count,
                        )
                    )
                    .order_by(subscription.modified_at)
                    .limit(limit)
                )
            ).all()
            claimed: list[ProgressDelivery] = []
            for (
                organization_id,
                consumer_key,
                workflow_run_group_id,
                arm_id,
                user_id,
                api_key_id,
                target_final_count,
                failure_count,
            ) in due:
                claim_token = uuid.uuid4().hex
                # Rechecked in the UPDATE, so of two workers that both read this row only one claims it.
                won = await session.scalar(
                    update(subscription)
                    .where(subscription.organization_id == organization_id)
                    .where(subscription.consumer_key == consumer_key)
                    .where(subscription.workflow_run_group_id == workflow_run_group_id)
                    .where(subscription.arm_id == arm_id)
                    .where(claimable)
                    .values(claim_token=claim_token, claim_expires_at=now + lease)
                    .returning(subscription.arm_id)
                )
                if won is not None:
                    claimed.append(
                        ProgressDelivery(
                            organization_id=organization_id,
                            consumer_key=consumer_key,
                            workflow_run_group_id=workflow_run_group_id,
                            arm_id=arm_id,
                            initiated_by_user_id=user_id,
                            initiated_by_api_key_id=api_key_id,
                            target_final_count=target_final_count,
                            claim_token=claim_token,
                            failure_count=failure_count,
                        )
                    )
            await session.commit()
            return claimed

    @db_operation("ack_workflow_run_group_progress")
    async def ack_progress(self, delivery: ProgressDelivery) -> bool:
        subscription = WorkflowRunGroupProgressSubscriptionModel
        async with self.Session() as session:
            deleted = await session.scalar(
                delete(subscription).where(_is_delivery(delivery)).returning(subscription.arm_id)
            )
            await session.commit()
            return deleted is not None

    @db_operation("renew_workflow_run_group_progress")
    async def renew_progress(self, delivery: ProgressDelivery, lease: timedelta) -> bool:
        """False means this claim was lost: it was released, replaced, or claimed again after it expired."""
        subscription = WorkflowRunGroupProgressSubscriptionModel
        async with self.Session() as session:
            renewed = await session.scalar(
                update(subscription)
                .where(_is_delivery(delivery))
                .values(claim_expires_at=naive_utc_now() + lease)
                .returning(subscription.arm_id)
            )
            await session.commit()
            return renewed is not None

    @db_operation("release_workflow_run_group_progress")
    async def release_progress(
        self, delivery: ProgressDelivery, *, failed: bool = False
    ) -> Literal["released", "dropped"] | None:
        """A failed delivery counts toward MAX_PROGRESS_DELIVERY_FAILURES, at which the subscription is deleted."""
        subscription = WorkflowRunGroupProgressSubscriptionModel
        async with self.Session() as session:
            if failed and await session.scalar(
                delete(subscription)
                .where(_is_delivery(delivery))
                .where(subscription.failure_count >= MAX_PROGRESS_DELIVERY_FAILURES - 1)
                .returning(subscription.arm_id)
            ):
                await session.commit()
                return "dropped"
            released = await session.scalar(
                update(subscription)
                .where(_is_delivery(delivery))
                .values(
                    claim_token=None,
                    claim_expires_at=None,
                    failure_count=subscription.failure_count + (1 if failed else 0),
                )
                .returning(subscription.arm_id)
            )
            await session.commit()
            return "released" if released is not None else None

    @db_operation("finish_workflow_run_group_if_complete")
    async def finish_group_if_complete(self, workflow_run_group_id: str) -> bool:
        async with self.Session() as session:
            group = await self._lock_group(session, workflow_run_group_id)
            if group is None or group.status == WorkflowRunGroupStatus.finished.value:
                await session.commit()
                return False
            unfinished = await session.scalar(
                select(func.count())
                .select_from(WorkflowRunGroupItemModel)
                .where(WorkflowRunGroupItemModel.workflow_run_group_id == workflow_run_group_id)
                .where(WorkflowRunGroupItemModel.state.not_in(_FINAL_ITEM_STATES))
            )
            if unfinished:
                await session.commit()
                return False
            now = naive_utc_now()
            await session.execute(
                update(WorkflowRunGroupModel)
                .where(WorkflowRunGroupModel.workflow_run_group_id == workflow_run_group_id)
                .values(status=WorkflowRunGroupStatus.finished.value, finished_at=now, modified_at=now)
            )
            await session.commit()
            return True

    @db_operation("count_workflow_run_steps")
    async def count_steps(self, workflow_run_ids: Sequence[str]) -> dict[str, int]:
        async with self.Session() as session:
            rows = await session.execute(
                select(TaskModel.workflow_run_id, func.count(StepModel.step_id))
                .join(StepModel, StepModel.task_id == TaskModel.task_id)
                .where(TaskModel.workflow_run_id.in_(workflow_run_ids))
                .group_by(TaskModel.workflow_run_id)
            )
            counts = {workflow_run_id: int(count) for workflow_run_id, count in rows.all()}
            return {workflow_run_id: counts.get(workflow_run_id, 0) for workflow_run_id in workflow_run_ids}

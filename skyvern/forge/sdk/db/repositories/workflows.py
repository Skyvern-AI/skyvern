from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Collection
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

import structlog
from sqlalchemy import Select, Subquery, exists, func, or_, select, text, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.orm import aliased
from sqlalchemy.sql.elements import ColumnElement

from skyvern.constants import DEFAULT_SCRIPT_RUN_ID, DEFAULT_WORKFLOW_TITLES, EMBER_RUN_CREATOR
from skyvern.exceptions import WorkflowPinnedByRunGroup
from skyvern.forge import app
from skyvern.forge.sdk.browser_action_policy import BrowserActionPolicy, declare_policy
from skyvern.forge.sdk.db._error_handling import db_operation
from skyvern.forge.sdk.db._sentinels import _UNSET
from skyvern.forge.sdk.db._soft_delete import exclude_deleted
from skyvern.forge.sdk.db.base_repository import BaseRepository
from skyvern.forge.sdk.db.enums import WorkflowBuildSource
from skyvern.forge.sdk.db.exceptions import NotFoundError
from skyvern.forge.sdk.db.list_totals import LIST_TOTAL_CAP, ListTotal, count_up_to, start_list_total_budget
from skyvern.forge.sdk.db.models import (
    AWSSecretParameterModel,
    AzureVaultCredentialParameterModel,
    BitwardenCreditCardDataParameterModel,
    BitwardenLoginCredentialParameterModel,
    BitwardenSensitiveInformationParameterModel,
    BrowserRecordingModel,
    CredentialParameterModel,
    FolderModel,
    OnePasswordCredentialParameterModel,
    OutputParameterModel,
    WorkflowModel,
    WorkflowParameterModel,
    WorkflowRunGroupModel,
    WorkflowRunModel,
    WorkflowScheduleModel,
    WorkflowTemplateModel,
)
from skyvern.forge.sdk.db.repositories.workflow_parameters import WorkflowParametersRepository
from skyvern.forge.sdk.db.tag_filters import workflow_tag_wpid_subqueries
from skyvern.forge.sdk.db.utils import (
    convert_to_workflow,
    escape_like_term,
    nullable_column_equals,
    serialize_proxy_location,
)
from skyvern.forge.sdk.services.request_principal import (
    get_request_principal,
    human_user_id,
    is_interactive_human,
    key_requester_id,
    requesting_user_id,
)
from skyvern.forge.sdk.workflow.browser_action_policy_enrollment import (
    carried_policy,
    read_policy,
    serialize_policy,
    stored_policy_version,
    with_policy,
)
from skyvern.forge.sdk.workflow.models.block import Block, ForLoopBlock, WhileLoopBlock
from skyvern.forge.sdk.workflow.models.parameter import OutputParameter
from skyvern.forge.sdk.workflow.models.workflow import (
    EMBER_TEST_WORKFLOW_CREATOR,
    WORKFLOW_HUMAN_SAVE,
    Workflow,
    WorkflowDefinition,
)
from skyvern.forge.sdk.workflow.runtime_completion import carried_contract, with_contract
from skyvern.schemas.runs import ProxyLocationInput
from skyvern.schemas.workflow_run_groups import WorkflowRunGroupStatus
from skyvern.schemas.workflows import WorkflowStatus

if TYPE_CHECKING:
    from skyvern.forge.sdk.db.base_alchemy_db import _SessionFactory

LOG = structlog.get_logger()
WORKFLOW_CREATION_LOCK_TIMEOUT_SECONDS = 10


def is_saved_workflow_version(model: type[WorkflowModel]) -> ColumnElement[bool]:
    return or_(model.created_by.is_(None), model.created_by != EMBER_TEST_WORKFLOW_CREATOR)


def _ember_edited_for(organization_id: str | None, edited_by: str | None) -> str | None:
    # Copilot saves inside the live request of the person it works for; a background save records nobody.
    return requesting_user_id(organization_id) if organization_id and edited_by == EMBER_RUN_CREATOR else None


def _save_provenance(organization_id: str | None, requested_by: str | None | object) -> str | None:
    """A key's save records the key; otherwise a supplied value, else the signed-in person's marker; None is unknown."""
    principal = get_request_principal()
    if not organization_id:
        return None
    key_actor = key_requester_id(principal, organization_id)
    if key_actor:
        return key_actor
    if requested_by is not _UNSET:
        # A copy or restore cannot vouch that a person approved the definition it writes.
        if isinstance(requested_by, str) and requested_by.startswith(WORKFLOW_HUMAN_SAVE):
            return None
        return cast(str | None, requested_by)
    user_id = human_user_id(principal, organization_id)
    if is_interactive_human(principal) and user_id:
        return f"{WORKFLOW_HUMAN_SAVE}{user_id}"
    return None


def _first_version_subquery(organization_id: str, workflow_permanent_ids: set[str] | None = None) -> Subquery:
    """Earliest non-test version per agent, deleted versions included: the row that names the agent's creator."""
    query = select(
        WorkflowModel.organization_id,
        WorkflowModel.workflow_permanent_id,
        func.min(WorkflowModel.version).label("min_version"),
    ).where(
        WorkflowModel.organization_id == organization_id,
        or_(WorkflowModel.created_by.is_(None), WorkflowModel.created_by != EMBER_TEST_WORKFLOW_CREATOR),
    )
    if workflow_permanent_ids is not None:
        query = query.where(WorkflowModel.workflow_permanent_id.in_(workflow_permanent_ids))
    return query.group_by(WorkflowModel.organization_id, WorkflowModel.workflow_permanent_id).subquery()


class WorkflowCreationLockTimeout(Exception):
    pass


class WorkflowFolderChangedError(ValueError):
    """The workflow moved after its folder access was checked for deletion."""


@dataclass(frozen=True)
class WorkflowDispatchState:
    run_with: str | None
    cache_key: str | None
    code_version: int | None


@dataclass(frozen=True)
class WorkflowDispatchUpdateResult:
    workflow: Workflow
    previous_dispatch_state: WorkflowDispatchState


def _align_block_output_parameters(workflow_definition: WorkflowDefinition) -> None:
    """Rebind each block's ``output_parameter`` to the reconciled instance
    from ``workflow_definition.parameters`` by key, recursing into nested
    loop block children.

    The reconcile helper mutates IDs on the top-level parameters list only.
    When a caller round-trips the definition through
    ``model_validate(model_dump(...))`` or constructs blocks with fresh
    ``OutputParameter`` instances, the block-level field is a distinct
    object from the top-level entry and won't pick up the reconciled ID
    unless we rebind it here.
    """
    key_to_output_parameter: dict[str, OutputParameter] = {
        p.key: p for p in workflow_definition.parameters if isinstance(p, OutputParameter)
    }
    if not key_to_output_parameter:
        return

    def _visit(blocks: list[Block]) -> None:
        for block in blocks:
            canonical = key_to_output_parameter.get(block.output_parameter.key)
            if canonical is not None and canonical is not block.output_parameter:
                block.output_parameter = canonical
            if isinstance(block, (ForLoopBlock, WhileLoopBlock)):
                _visit(block.loop_blocks)

    _visit(workflow_definition.blocks)


async def _refuse_if_pinned_by_run_group(session: AsyncSession, workflow_id: str) -> None:
    pinned = await session.scalar(
        select(WorkflowRunGroupModel.workflow_run_group_id)
        .where(WorkflowRunGroupModel.workflow_id == workflow_id)
        # Two branches, so each stays inside its own partial index on workflow_run_groups.
        .where(
            or_(
                WorkflowRunGroupModel.status.in_(
                    [WorkflowRunGroupStatus.active.value, WorkflowRunGroupStatus.cancel_requested.value]
                ),
                WorkflowRunGroupModel.status == WorkflowRunGroupStatus.paused.value,
            )
        )
        .limit(1)
    )
    if pinned is not None:
        raise WorkflowPinnedByRunGroup(workflow_id)


def with_carried_browser_settings(definition: dict[str, Any], previous_definition: object) -> dict[str, Any]:
    """An absent key keeps the previous definition's settings and an explicit null clears them, because the
    editor rebuilds definitions from a fixed key list and would otherwise drop the setting on every save."""
    if "browser_settings" in definition or not isinstance(previous_definition, dict):
        return definition
    if "browser_settings" not in previous_definition:
        return definition
    return {**definition, "browser_settings": previous_definition["browser_settings"]}


class WorkflowsRepository(BaseRepository):
    """Database operations for workflow management."""

    def __init__(
        self,
        session_factory: _SessionFactory,
        debug_enabled: bool = False,
        is_retryable_error_fn: Callable[[SQLAlchemyError], bool] | None = None,
        db_engine: AsyncEngine | None = None,
        sqlite_workflow_creation_lock: asyncio.Lock | None = None,
    ) -> None:
        super().__init__(session_factory, debug_enabled, is_retryable_error_fn)
        self._db_engine = db_engine
        self._sqlite_workflow_creation_lock = sqlite_workflow_creation_lock

    @asynccontextmanager
    async def acquire_workflow_creation_lock(self, lock_key: str) -> AsyncIterator[None]:
        if self._sqlite_workflow_creation_lock is None and self._db_engine is None:
            raise RuntimeError("Workflow creation locking requires a database engine")

        async with AsyncExitStack() as stack:
            lock_timeout = asyncio.timeout(WORKFLOW_CREATION_LOCK_TIMEOUT_SECONDS)
            try:
                async with lock_timeout:
                    if self._sqlite_workflow_creation_lock is not None:
                        await stack.enter_async_context(self._sqlite_workflow_creation_lock)
                    await stack.enter_async_context(
                        self._workflow_creation_transaction(
                            None if self._sqlite_workflow_creation_lock is not None else lock_key
                        )
                    )
            except TimeoutError as exc:
                if lock_timeout.expired():
                    raise WorkflowCreationLockTimeout from exc
                raise
            yield

    @asynccontextmanager
    async def _workflow_creation_transaction(self, lock_key: str | None = None) -> AsyncIterator[None]:
        if self._db_engine is None:
            raise RuntimeError("Workflow creation locking requires a database engine")
        if lock_key is not None:
            while True:
                async with self._db_engine.connect() as connection, connection.begin():
                    acquired = await connection.scalar(
                        text("SELECT pg_try_advisory_xact_lock(hashtext(:key))"),
                        {"key": lock_key},
                    )
                    if acquired:
                        async with self.Session.bind_connection(connection):
                            yield
                        return
                # ponytail: Polling frees the SQL pool; use a lock service if this key becomes hot.
                await asyncio.sleep(0.1)
        async with self._db_engine.connect() as connection, connection.begin():
            async with self.Session.bind_connection(connection):
                yield

    @asynccontextmanager
    async def version_write_transaction(self, workflow_permanent_id: str | None = None) -> AsyncIterator[None]:
        """Bind every write in the block to one transaction.

        A save allocates its version row before it can build the definition that fills it (the
        definition is keyed by the new ``workflow_id``). Committing the row first publishes an
        empty workflow as the latest version, so every write between entering and leaving this
        block becomes visible at once instead. Updates also serialize with deletion for this workflow.
        """
        if workflow_permanent_id is None:
            async with self._workflow_creation_transaction():
                yield
        else:
            async with self.acquire_workflow_creation_lock(workflow_permanent_id):
                yield

    async def _latest_version_definition(
        self, session: Any, workflow_permanent_id: str, organization_id: str | None
    ) -> object | None:
        """Deliberately does NOT exclude soft-deleted rows, unlike the read used at bind time.

        `create_workflow_from_request` numbers the new version off this same row set
        (`filter_deleted=False`), so "previous version" has to mean the same thing here. Skipping
        deleted rows would let deleting the enrolled version silently unenroll the next save — a
        clear, which no ordinary save is allowed to perform.
        """
        query = (
            select(WorkflowModel.workflow_definition)
            .filter_by(workflow_permanent_id=workflow_permanent_id)
            .order_by(WorkflowModel.version.desc())
            .limit(1)
        )
        if organization_id:
            query = query.filter_by(organization_id=organization_id)
        return await session.scalar(query)

    @db_operation("rename_workflow_if_still_default")
    async def rename_workflow_if_still_default(
        self,
        workflow_id: str,
        workflow_permanent_id: str,
        organization_id: str,
        title: str,
    ) -> bool:
        """Name a workflow only while it is still unnamed, atomically; returns whether it renamed.

        Deliberately does not stamp ``created_by``/``edited_by`` — naming is not authorship, and
        ``is_workflow_copilot_authored`` treats any copilot stamp as permanent lineage.
        """
        newer_version_exists = (
            select(WorkflowModel.workflow_id)
            .filter_by(workflow_permanent_id=workflow_permanent_id, organization_id=organization_id)
            .filter(WorkflowModel.workflow_id != workflow_id)
            .filter(WorkflowModel.deleted_at.is_(None))
            .filter(or_(WorkflowModel.created_by.is_(None), WorkflowModel.created_by != EMBER_TEST_WORKFLOW_CREATOR))
            .filter(
                WorkflowModel.version
                > select(WorkflowModel.version).filter_by(workflow_id=workflow_id).scalar_subquery()
            )
        )
        rename_query = (
            update(WorkflowModel)
            .where(WorkflowModel.workflow_id == workflow_id)
            .where(WorkflowModel.workflow_permanent_id == workflow_permanent_id)
            .where(WorkflowModel.organization_id == organization_id)
            .where(WorkflowModel.deleted_at.is_(None))
            .where(WorkflowModel.title.in_(DEFAULT_WORKFLOW_TITLES))
            .where(~exists(newer_version_exists))
            .values(title=title)
        )
        async with self.Session() as session:
            result = await session.execute(rename_query)
            await session.commit()
            return bool(result.rowcount)

    @db_operation("create_workflow")
    async def create_workflow(
        self,
        title: str,
        workflow_definition: dict[str, Any],
        organization_id: str | None = None,
        description: str | None = None,
        proxy_location: ProxyLocationInput = None,
        webhook_callback_url: str | None = None,
        max_screenshot_scrolling_times: int | None = None,
        max_elapsed_time_minutes: int | None = None,
        extra_http_headers: dict[str, str] | None = None,
        cdp_connect_headers: dict[str, str] | None = None,
        totp_verification_url: str | None = None,
        totp_identifier: str | None = None,
        persist_browser_session: bool = False,
        reuse_browser_session: bool = False,
        mask_secrets: bool = False,
        pin_saved_session_ip: bool = False,
        browser_profile_id: str | None = None,
        browser_profile_key: str | None = None,
        model: dict[str, Any] | None = None,
        workflow_permanent_id: str | None = None,
        version: int | None = None,
        is_saved_task: bool = False,
        status: WorkflowStatus = WorkflowStatus.published,
        run_with: str | None = None,
        browser_type: str | None = None,
        ai_fallback: bool = True,
        cache_key: str | None = None,
        adaptive_caching: bool = False,
        enable_self_healing: bool = False,
        code_version: int | None = None,
        generate_script_on_terminal: bool = False,
        run_sequentially: bool = False,
        sequential_key: str | None = None,
        folder_id: str | None = None,
        created_by: str | None = None,
        edited_by: str | None = None,
        edited_for: str | None | object = _UNSET,
        build_source: WorkflowBuildSource | None = None,
        workflow_id: str | None = None,
        requested_by: str | None | object = _UNSET,
    ) -> Workflow:
        async with self.Session() as session:
            # Policy is never taken from the caller's definition: a new version inherits exactly what
            # the previous one stored, so no save path can add, widen or clear an enrollment.
            previous_definition = (
                await self._latest_version_definition(session, workflow_permanent_id, organization_id)
                if workflow_permanent_id and version != 1
                else None
            )
            workflow = WorkflowModel(
                organization_id=organization_id,
                title=title,
                description=description,
                workflow_definition=with_policy(
                    with_carried_browser_settings(workflow_definition, previous_definition),
                    carried_policy(previous_definition),
                ),
                proxy_location=serialize_proxy_location(proxy_location),
                webhook_callback_url=webhook_callback_url,
                totp_verification_url=totp_verification_url,
                totp_identifier=totp_identifier,
                max_screenshot_scrolling_times=max_screenshot_scrolling_times,
                max_elapsed_time_minutes=max_elapsed_time_minutes,
                extra_http_headers=extra_http_headers,
                cdp_connect_headers=cdp_connect_headers,
                persist_browser_session=persist_browser_session,
                reuse_browser_session=reuse_browser_session,
                mask_secrets=mask_secrets,
                pin_saved_session_ip=pin_saved_session_ip,
                browser_profile_id=browser_profile_id,
                browser_profile_key=browser_profile_key,
                model=model,
                is_saved_task=is_saved_task,
                status=status,
                run_with=run_with,
                browser_type=browser_type,
                ai_fallback=ai_fallback,
                cache_key=cache_key or DEFAULT_SCRIPT_RUN_ID,
                adaptive_caching=adaptive_caching,
                enable_self_healing=enable_self_healing,
                code_version=code_version,
                generate_script_on_terminal=generate_script_on_terminal,
                run_sequentially=run_sequentially,
                sequential_key=sequential_key,
                folder_id=folder_id,
                created_by=created_by,
                edited_by=edited_by,
                edited_for=(
                    _ember_edited_for(organization_id, edited_by)
                    if edited_for is _UNSET
                    else cast(str | None, edited_for)
                ),
                build_source=build_source,
                requested_by=_save_provenance(organization_id, requested_by),
            )
            if workflow_permanent_id:
                workflow.workflow_permanent_id = workflow_permanent_id
            if workflow_id:
                workflow.workflow_id = workflow_id
            if version:
                workflow.version = version
            # Serialize creates with folder cascades so the cascade sees this row or rejects the create.
            if folder_id:
                # Validate folder exists and belongs to the same organization
                folder_stmt = (
                    select(FolderModel)
                    .where(FolderModel.folder_id == folder_id)
                    .where(FolderModel.organization_id == organization_id)
                    .where(FolderModel.deleted_at.is_(None))
                    .with_for_update()
                )
                folder_model = await session.scalar(folder_stmt)
                if not folder_model:
                    raise ValueError(
                        f"Folder {folder_id} not found or does not belong to organization {organization_id}"
                    )
                folder_model.modified_at = datetime.now(UTC).replace(tzinfo=None)

            session.add(workflow)
            await session.commit()
            await session.refresh(workflow)
            return convert_to_workflow(workflow, self.debug_enabled)

    @db_operation("get_browser_action_policy")
    async def get_browser_action_policy(
        self, workflow_id: str, organization_id: str | None = None
    ) -> BrowserActionPolicy | None:
        """The workflow version's enrolled policy, or None. Raises ValueError on corrupt stored data
        so an unreadable enrollment fails the run instead of silently unenrolling it."""
        query = exclude_deleted(
            select(WorkflowModel.workflow_definition).filter_by(workflow_id=workflow_id), WorkflowModel
        )
        if organization_id:
            query = query.filter_by(organization_id=organization_id)
        async with self.Session() as session:
            return read_policy(await session.scalar(query))

    @db_operation("set_browser_action_policy")
    async def set_browser_action_policy(
        self,
        workflow_id: str,
        organization_id: str,
        allowed_origin_urls: list[str] | None,
    ) -> BrowserActionPolicy | None:
        """Replace (or, with `allowed_origin_urls=None`, clear) the version's policy.

        The policy version is minted here, inside the read-modify-write, so concurrent replacements
        cannot mint the same one. It advances for the life of an enrollment and restarts after a
        clear — a clear is an operator de-enrolling the version, not an edit to a live policy.

        Runs already past binding keep the policy they resolved; only subsequent runs see this.
        """
        async with self.Session() as session:
            query = exclude_deleted(
                select(WorkflowModel).filter_by(workflow_id=workflow_id, organization_id=organization_id),
                WorkflowModel,
            ).with_for_update()
            workflow = (await session.scalars(query)).first()
            if not workflow:
                raise NotFoundError("Workflow not found")

            definition: dict[str, Any] = workflow.workflow_definition or {}
            policy: BrowserActionPolicy | None = None
            if allowed_origin_urls is not None:
                policy = declare_policy(
                    owner_id=organization_id,
                    origin_urls=allowed_origin_urls,
                    version=stored_policy_version(definition) + 1,
                )
            workflow.workflow_definition = with_policy(
                definition, serialize_policy(policy) if policy is not None else None
            )
            await session.commit()
            return policy

    @db_operation("soft_delete_workflow_by_id")
    async def soft_delete_workflow_by_id(self, workflow_id: str, organization_id: str) -> None:
        async with self.Session() as session:
            # soft delete the workflow by setting the deleted_at field to the current time
            update_deleted_at_query = (
                update(WorkflowModel)
                .where(WorkflowModel.workflow_id == workflow_id)
                .where(WorkflowModel.organization_id == organization_id)
                .where(WorkflowModel.deleted_at.is_(None))
                .values(deleted_at=datetime.now(UTC))
            )
            await session.execute(update_deleted_at_query)
            await session.commit()

    @db_operation("is_workflow_copilot_authored")
    async def is_ember_authored(self, workflow_permanent_id: str, organization_id: str) -> bool:
        """Any saved version stamped by copilot marks the lineage. Test snapshots do not. The latest row is not a
        durable signal: user saves re-stamp created_by/edited_by. Deleted versions still count —
        provenance is historical."""
        ember_version_exists = (
            select(WorkflowModel.workflow_id)
            .filter_by(workflow_permanent_id=workflow_permanent_id, organization_id=organization_id)
            .filter(or_(WorkflowModel.created_by == EMBER_RUN_CREATOR, WorkflowModel.edited_by == EMBER_RUN_CREATOR))
            .filter(or_(WorkflowModel.created_by.is_(None), WorkflowModel.created_by != EMBER_TEST_WORKFLOW_CREATOR))
            .limit(1)
        )
        async with self.Session() as session:
            return (await session.scalar(ember_version_exists)) is not None

    @db_operation("get_workflow")
    async def get_workflow(self, workflow_id: str, organization_id: str | None = None) -> Workflow | None:
        async with self.Session() as session:
            get_workflow_query = exclude_deleted(
                select(WorkflowModel).filter_by(workflow_id=workflow_id), WorkflowModel
            )
            if organization_id:
                get_workflow_query = get_workflow_query.filter_by(organization_id=organization_id)
            if workflow := (await session.scalars(get_workflow_query)).first():
                is_template = (
                    await self.is_workflow_template(
                        workflow_permanent_id=workflow.workflow_permanent_id,
                        organization_id=workflow.organization_id,
                    )
                    if organization_id
                    else False
                )
                return convert_to_workflow(
                    workflow,
                    self.debug_enabled,
                    is_template=is_template,
                )
            return None

    @db_operation("get_workflow_by_permanent_id")
    async def get_workflow_by_permanent_id(
        self,
        workflow_permanent_id: str,
        organization_id: str | None = None,
        version: int | None = None,
        ignore_version: int | None = None,
        filter_deleted: bool = True,
    ) -> Workflow | None:
        get_workflow_query = select(WorkflowModel).filter_by(workflow_permanent_id=workflow_permanent_id)
        if filter_deleted:
            # History/version allocation opts out with filter_deleted=False; ordinary
            # saved-workflow resolution must not select an in-flight test snapshot.
            get_workflow_query = get_workflow_query.filter(
                WorkflowModel.deleted_at.is_(None),
                is_saved_workflow_version(WorkflowModel),
            )
        if organization_id:
            get_workflow_query = get_workflow_query.filter_by(organization_id=organization_id)
        if version:
            get_workflow_query = get_workflow_query.filter_by(version=version)
        if ignore_version:
            get_workflow_query = get_workflow_query.filter(WorkflowModel.version != ignore_version)
        # Result.first() does not emit LIMIT, so without this the query fetches and discards every
        # version row for the wpid — cost grows with each edit the workflow has ever received.
        get_workflow_query = get_workflow_query.order_by(WorkflowModel.version.desc()).limit(1)
        async with self.Session() as session:
            if workflow := (await session.scalars(get_workflow_query)).first():
                is_template = (
                    await self.is_workflow_template(
                        workflow_permanent_id=workflow.workflow_permanent_id,
                        organization_id=workflow.organization_id,
                    )
                    if organization_id
                    else False
                )
                return convert_to_workflow(
                    workflow,
                    self.debug_enabled,
                    is_template=is_template,
                )
            return None

    @db_operation("get_workflow_browser_profile_id")
    async def get_workflow_browser_profile_id(
        self, workflow_permanent_id: str, organization_id: str, version: int | None = None
    ) -> str | None:
        """The saved browser profile of the version get_workflow_by_permanent_id would return."""
        query = select(WorkflowModel.browser_profile_id).where(
            WorkflowModel.workflow_permanent_id == workflow_permanent_id,
            WorkflowModel.organization_id == organization_id,
            WorkflowModel.deleted_at.is_(None),
            or_(WorkflowModel.created_by.is_(None), WorkflowModel.created_by != EMBER_TEST_WORKFLOW_CREATOR),
        )
        if version:
            query = query.where(WorkflowModel.version == version)
        async with self.Session() as session:
            return await session.scalar(query.order_by(WorkflowModel.version.desc()).limit(1))

    @db_operation("get_workflow_original_creators")
    async def get_workflow_original_creators(
        self, workflow_permanent_ids: set[str], organization_id: str
    ) -> dict[str, str | None]:
        if not workflow_permanent_ids:
            return {}
        async with self.Session() as session:
            workflow_ids = (
                select(WorkflowModel.organization_id, WorkflowModel.workflow_permanent_id)
                .where(
                    WorkflowModel.organization_id == organization_id,
                    WorkflowModel.workflow_permanent_id.in_(workflow_permanent_ids),
                )
                .group_by(WorkflowModel.organization_id, WorkflowModel.workflow_permanent_id)
                .subquery()
            )
            first_versions = _first_version_subquery(organization_id, workflow_permanent_ids)
            result = await session.execute(
                select(workflow_ids.c.workflow_permanent_id, WorkflowModel.created_by)
                .select_from(workflow_ids)
                .outerjoin(
                    first_versions,
                    (workflow_ids.c.organization_id == first_versions.c.organization_id)
                    & (workflow_ids.c.workflow_permanent_id == first_versions.c.workflow_permanent_id),
                )
                .outerjoin(
                    WorkflowModel,
                    (WorkflowModel.organization_id == workflow_ids.c.organization_id)
                    & (WorkflowModel.workflow_permanent_id == workflow_ids.c.workflow_permanent_id)
                    & (WorkflowModel.version == first_versions.c.min_version),
                )
            )
            return dict(result.all())

    @db_operation("get_workflow_for_workflow_run")
    async def get_workflow_for_workflow_run(
        self,
        workflow_run_id: str,
        organization_id: str | None = None,
        filter_deleted: bool = True,
    ) -> Workflow | None:
        get_workflow_query = select(WorkflowModel)

        if filter_deleted:
            get_workflow_query = get_workflow_query.filter(WorkflowModel.deleted_at.is_(None))

        get_workflow_query = get_workflow_query.join(
            WorkflowRunModel,
            WorkflowRunModel.workflow_id == WorkflowModel.workflow_id,
        )

        if organization_id:
            get_workflow_query = get_workflow_query.filter(WorkflowRunModel.organization_id == organization_id)

        get_workflow_query = get_workflow_query.filter(WorkflowRunModel.workflow_run_id == workflow_run_id)
        async with self.Session() as session:
            if workflow := (await session.scalars(get_workflow_query)).first():
                is_template = (
                    await self.is_workflow_template(
                        workflow_permanent_id=workflow.workflow_permanent_id,
                        organization_id=workflow.organization_id,
                    )
                    if organization_id
                    else False
                )
                return convert_to_workflow(
                    workflow,
                    self.debug_enabled,
                    is_template=is_template,
                )
            return None

    @db_operation("get_workflow_permanent_id_created_at")
    async def get_workflow_permanent_id_created_at(
        self,
        workflow_permanent_id: str,
        organization_id: str,
    ) -> datetime | None:
        """Return the earliest version timestamp for a workflow permanent ID.

        Deleted versions remain part of the permanent ID's history, so this query
        intentionally does not apply the usual soft-delete filter.
        """
        async with self.Session() as session:
            return await session.scalar(
                select(func.min(WorkflowModel.created_at)).where(
                    WorkflowModel.workflow_permanent_id == workflow_permanent_id,
                    WorkflowModel.organization_id == organization_id,
                )
            )

    @db_operation("get_workflow_versions_by_permanent_id")
    async def get_workflow_versions_by_permanent_id(
        self,
        workflow_permanent_id: str,
        organization_id: str | None = None,
        filter_deleted: bool = True,
    ) -> list[Workflow]:
        """
        Get all versions of a workflow by its permanent ID, ordered by version descending (newest first).
        """
        get_workflows_query = select(WorkflowModel).filter_by(workflow_permanent_id=workflow_permanent_id)
        if filter_deleted:
            get_workflows_query = get_workflows_query.filter(
                WorkflowModel.deleted_at.is_(None),
                or_(WorkflowModel.created_by.is_(None), WorkflowModel.created_by != EMBER_TEST_WORKFLOW_CREATOR),
            )
        if organization_id:
            get_workflows_query = get_workflows_query.filter_by(organization_id=organization_id)
        get_workflows_query = get_workflows_query.order_by(WorkflowModel.version.desc())

        async with self.Session() as session:
            workflows = (await session.scalars(get_workflows_query)).all()
            template_permanent_ids: set[str] = set()
            if workflows and organization_id:
                template_permanent_ids = await self.get_org_template_permanent_ids(
                    organization_id, workflow_permanent_ids={workflow_permanent_id}
                )

            return [
                convert_to_workflow(
                    workflow,
                    self.debug_enabled,
                    is_template=workflow.workflow_permanent_id in template_permanent_ids,
                )
                for workflow in workflows
            ]

    @db_operation("get_workflows_by_permanent_ids")
    async def get_workflows_by_permanent_ids(
        self,
        workflow_permanent_ids: list[str],
        organization_id: str | None = None,
        page: int = 1,
        page_size: int = 10,
        title: str = "",
        statuses: list[WorkflowStatus] | None = None,
    ) -> list[Workflow]:
        """
        Get all workflows with the latest version for the organization.
        """
        if page < 1:
            raise ValueError(f"Page must be greater than 0, got {page}")
        db_page = page - 1
        async with self.Session() as session:
            subquery = (
                select(
                    WorkflowModel.workflow_permanent_id,
                    func.max(WorkflowModel.version).label("max_version"),
                )
                .where(WorkflowModel.workflow_permanent_id.in_(workflow_permanent_ids))
                .where(WorkflowModel.deleted_at.is_(None))
                .where(or_(WorkflowModel.created_by.is_(None), WorkflowModel.created_by != EMBER_TEST_WORKFLOW_CREATOR))
                .group_by(
                    WorkflowModel.workflow_permanent_id,
                )
                .subquery()
            )
            main_query = select(WorkflowModel).join(
                subquery,
                (WorkflowModel.workflow_permanent_id == subquery.c.workflow_permanent_id)
                & (WorkflowModel.version == subquery.c.max_version),
            )
            if organization_id:
                main_query = main_query.where(WorkflowModel.organization_id == organization_id)
            if title:
                main_query = main_query.where(WorkflowModel.title.ilike(f"%{escape_like_term(title)}%", escape="\\"))
            if statuses:
                main_query = main_query.where(WorkflowModel.status.in_(statuses))
            main_query = (
                main_query.order_by(WorkflowModel.created_at.desc()).limit(page_size).offset(db_page * page_size)
            )
            workflows = (await session.scalars(main_query)).all()

            # Map template status by permanent_id so API responses surface is_template
            template_permanent_ids: set[str] = set()
            if workflows and organization_id:
                template_permanent_ids = await self.get_org_template_permanent_ids(organization_id)

            return [
                convert_to_workflow(
                    workflow,
                    self.debug_enabled,
                    is_template=workflow.workflow_permanent_id in template_permanent_ids,
                )
                for workflow in workflows
            ]

    @db_operation("get_existing_permanent_ids")
    async def get_existing_permanent_ids(
        self,
        workflow_permanent_ids: list[str],
        organization_id: str,
    ) -> set[str]:
        """Return the subset of ``workflow_permanent_ids`` that exist as
        non-deleted workflows in the org, filtering out soft-deleted workflows."""
        if not workflow_permanent_ids:
            return set()
        principal = get_request_principal()
        accessible_folder_ids = await app.AGENT_FUNCTION.accessible_workflow_folder_ids(principal)
        scoped_folder_ceiling = (
            principal is not None and principal.api_key_access_mode == "scoped" and principal.api_key_reach == "folders"
        )
        async with self.Session() as session:
            stmt = (
                select(WorkflowModel.workflow_permanent_id)
                .where(WorkflowModel.organization_id == organization_id)
                .where(WorkflowModel.workflow_permanent_id.in_(workflow_permanent_ids))
                .where(WorkflowModel.deleted_at.is_(None))
                .distinct()
            )
            if accessible_folder_ids is not None:
                # Folder moves only touch the latest live version, so judge each workflow by that version.
                latest = aliased(WorkflowModel)
                current_folder_id = (
                    select(latest.folder_id)
                    .where(
                        latest.organization_id == organization_id,
                        latest.workflow_permanent_id == WorkflowModel.workflow_permanent_id,
                        latest.deleted_at.is_(None),
                    )
                    .order_by(latest.version.desc())
                    .limit(1)
                    .correlate_except(latest)
                    .scalar_subquery()
                )
                folder_filter = current_folder_id.in_(accessible_folder_ids)
                if not scoped_folder_ceiling:
                    folder_filter = or_(current_folder_id.is_(None), folder_filter)
                stmt = stmt.where(folder_filter)
            return set((await session.execute(stmt)).scalars().all())

    @db_operation("get_workflows_by_organization_id")
    async def get_workflows_by_organization_id(
        self,
        organization_id: str,
        page: int = 1,
        page_size: int = 10,
        only_saved_tasks: bool = False,
        only_workflows: bool = False,
        only_templates: bool = False,
        search_key: str | None = None,
        folder_id: str | None = None,
        statuses: list[WorkflowStatus] | None = None,
        workflow_tags: list[tuple[str | None, str | None]] | None = None,
    ) -> list[Workflow]:
        """
        Get all workflows with the latest version for the organization.

        Search semantics:
        - If `search_key` is provided, its value is used as a unified search term for
          `workflows.title`, `workflows.workflow_permanent_id`, `folders.title`, and
          workflow parameter metadata (key, description, and default_value).
        - If `search_key` is not provided, no search filtering is applied.
        - Parameter metadata search excludes soft-deleted parameter rows across parameter tables.

        Tag filtering (`workflow_tags`):
        - A list of (key, value) terms in three shapes: exact ``(key, value)``,
          group/key-only ``(key, None)``, and label/value-only ``(None, value)``.
        - The filter is AND across distinct terms, with OR within a key for exact
          terms sharing that key (so ``env:prod`` + ``env:staging`` is ``env IN
          (prod, staging)``). One semi-join subquery is emitted per term group —
          a normalized event row can't satisfy two different ``key=`` predicates
          at once, so a single conjunctive subquery would match nothing.
        - A value-only term matches that label across any/no group; a key-only
          term matches any value within the group.
        - Matches only the current value of each tag: superseded and soft-deleted
          event rows are excluded, mirroring the active-tag read path.
        """
        if page < 1:
            raise ValueError(f"Page must be greater than 0, got {page}")
        db_page = page - 1
        main_query = await self._workflows_by_organization_id_query(
            organization_id,
            only_saved_tasks=only_saved_tasks,
            only_workflows=only_workflows,
            only_templates=only_templates,
            search_key=search_key,
            folder_id=folder_id,
            statuses=statuses,
            workflow_tags=workflow_tags,
        )
        async with self.Session() as session:
            main_query = (
                main_query.order_by(WorkflowModel.created_at.desc()).limit(page_size).offset(db_page * page_size)
            )
            rows = (await session.execute(main_query)).all()
            template_permanent_ids: set[str] = set()
            if rows and organization_id:
                page_permanent_ids = {workflow_model.workflow_permanent_id for workflow_model, _, _ in rows}
                template_permanent_ids = await self.get_org_template_permanent_ids(
                    organization_id, workflow_permanent_ids=page_permanent_ids
                )

            workflows: list[Workflow] = []
            for workflow_model, original_created_by, original_created_at in rows:
                workflow = convert_to_workflow(
                    workflow_model,
                    self.debug_enabled,
                    is_template=workflow_model.workflow_permanent_id in template_permanent_ids,
                )
                workflow.set_original_created_by(original_created_by)
                workflow.original_created_at = original_created_at
                workflows.append(workflow)
            return workflows

    @db_operation("count_workflows_by_organization_id", log_errors=False)
    async def count_workflows_by_organization_id(
        self,
        organization_id: str,
        only_saved_tasks: bool = False,
        only_workflows: bool = False,
        only_templates: bool = False,
        search_key: str | None = None,
        folder_id: str | None = None,
        statuses: list[WorkflowStatus] | None = None,
        workflow_tags: list[tuple[str | None, str | None]] | None = None,
    ) -> ListTotal:
        query = await self._workflows_by_organization_id_query(
            organization_id,
            only_saved_tasks=only_saved_tasks,
            only_workflows=only_workflows,
            only_templates=only_templates,
            search_key=search_key,
            folder_id=folder_id,
            statuses=statuses,
            workflow_tags=workflow_tags,
        )
        async with self.Session() as session:
            await start_list_total_budget(session)
            counted = await count_up_to(
                session, query.with_only_columns(WorkflowModel.workflow_permanent_id), LIST_TOTAL_CAP
            )
        return ListTotal.from_counted(counted, LIST_TOTAL_CAP)

    async def _workflows_by_organization_id_query(
        self,
        organization_id: str,
        *,
        only_saved_tasks: bool,
        only_workflows: bool,
        only_templates: bool,
        search_key: str | None,
        folder_id: str | None,
        statuses: list[WorkflowStatus] | None,
        workflow_tags: list[tuple[str | None, str | None]] | None,
    ) -> Select[tuple[WorkflowModel, str | None, datetime | None]]:
        """The latest live version of each visible workflow, filtered, unordered and unpaged; shared by the page
        and its count."""
        principal = get_request_principal()
        accessible_folder_ids = await app.AGENT_FUNCTION.accessible_workflow_folder_ids(principal)
        scoped_folder_ceiling = (
            principal is not None and principal.api_key_access_mode == "scoped" and principal.api_key_reach == "folders"
        )
        subquery = (
            select(
                WorkflowModel.organization_id,
                WorkflowModel.workflow_permanent_id,
                func.max(WorkflowModel.version).label("max_version"),
            )
            .where(WorkflowModel.organization_id == organization_id)
            .where(WorkflowModel.deleted_at.is_(None))
            .where(or_(WorkflowModel.created_by.is_(None), WorkflowModel.created_by != EMBER_TEST_WORKFLOW_CREATOR))
            .group_by(
                WorkflowModel.organization_id,
                WorkflowModel.workflow_permanent_id,
            )
            .subquery()
        )
        # Saves re-stamp created_by on each new version, so the true creator is the earliest version's row,
        # found the same way as get_workflow_original_creators so the list and the delete check agree.
        origin = aliased(WorkflowModel)
        first_versions = _first_version_subquery(organization_id)
        # Deleted versions still count toward when the agent was born, as in get_workflow_permanent_id_created_at.
        lineage = aliased(WorkflowModel)
        first_created_at = (
            select(func.min(lineage.created_at))
            .where(
                lineage.organization_id == WorkflowModel.organization_id,
                lineage.workflow_permanent_id == WorkflowModel.workflow_permanent_id,
            )
            .correlate(WorkflowModel)
            .scalar_subquery()
        )
        main_query = (
            select(WorkflowModel, origin.created_by, first_created_at)
            .join(
                subquery,
                (WorkflowModel.organization_id == subquery.c.organization_id)
                & (WorkflowModel.workflow_permanent_id == subquery.c.workflow_permanent_id)
                & (WorkflowModel.version == subquery.c.max_version),
            )
            .join(
                first_versions,
                (first_versions.c.organization_id == subquery.c.organization_id)
                & (first_versions.c.workflow_permanent_id == subquery.c.workflow_permanent_id),
            )
            .join(
                origin,
                (origin.organization_id == first_versions.c.organization_id)
                & (origin.workflow_permanent_id == first_versions.c.workflow_permanent_id)
                & (origin.version == first_versions.c.min_version),
            )
            .outerjoin(
                FolderModel,
                (WorkflowModel.folder_id == FolderModel.folder_id)
                & (FolderModel.organization_id == WorkflowModel.organization_id),
            )
        )
        if only_saved_tasks:
            main_query = main_query.where(WorkflowModel.is_saved_task.is_(True))
        elif only_workflows:
            main_query = main_query.where(WorkflowModel.is_saved_task.is_(False))
        if only_templates:
            # Filter by workflow_templates table (templates at permanent_id level)
            template_subquery = select(WorkflowTemplateModel.workflow_permanent_id).where(
                WorkflowTemplateModel.organization_id == organization_id,
                WorkflowTemplateModel.deleted_at.is_(None),
            )
            main_query = main_query.where(WorkflowModel.workflow_permanent_id.in_(template_subquery))
        if statuses:
            main_query = main_query.where(WorkflowModel.status.in_(statuses))
        if folder_id:
            main_query = main_query.where(WorkflowModel.folder_id == folder_id)
        if accessible_folder_ids is not None:
            folder_filter = WorkflowModel.folder_id.in_(accessible_folder_ids)
            if not scoped_folder_ceiling:
                folder_filter = or_(WorkflowModel.folder_id.is_(None), folder_filter)
            main_query = main_query.where(folder_filter)
        if workflow_tags:
            for subquery in workflow_tag_wpid_subqueries(workflow_tags, organization_id):
                main_query = main_query.where(WorkflowModel.workflow_permanent_id.in_(subquery))
        if search_key:
            search_like = f"%{escape_like_term(search_key)}%"
            title_like = WorkflowModel.title.ilike(search_like, escape="\\")
            folder_title_like = FolderModel.title.ilike(search_like, escape="\\")
            workflow_permanent_id_like = WorkflowModel.workflow_permanent_id.icontains(search_key, autoescape=True)

            parameter_filters = [
                # WorkflowParameterModel
                exists(
                    select(1)
                    .select_from(WorkflowParameterModel)
                    .where(WorkflowParameterModel.workflow_id == WorkflowModel.workflow_id)
                    .where(WorkflowParameterModel.deleted_at.is_(None))
                    .where(
                        or_(
                            WorkflowParameterModel.key.ilike(search_like, escape="\\"),
                            WorkflowParameterModel.description.ilike(search_like, escape="\\"),
                            WorkflowParameterModel.default_value.ilike(search_like, escape="\\"),
                        )
                    )
                ),
                # OutputParameterModel
                exists(
                    select(1)
                    .select_from(OutputParameterModel)
                    .where(OutputParameterModel.workflow_id == WorkflowModel.workflow_id)
                    .where(OutputParameterModel.deleted_at.is_(None))
                    .where(
                        or_(
                            OutputParameterModel.key.ilike(search_like, escape="\\"),
                            OutputParameterModel.description.ilike(search_like, escape="\\"),
                        )
                    )
                ),
                # AWSSecretParameterModel
                exists(
                    select(1)
                    .select_from(AWSSecretParameterModel)
                    .where(AWSSecretParameterModel.workflow_id == WorkflowModel.workflow_id)
                    .where(AWSSecretParameterModel.deleted_at.is_(None))
                    .where(
                        or_(
                            AWSSecretParameterModel.key.ilike(search_like, escape="\\"),
                            AWSSecretParameterModel.description.ilike(search_like, escape="\\"),
                        )
                    )
                ),
                # BitwardenLoginCredentialParameterModel
                exists(
                    select(1)
                    .select_from(BitwardenLoginCredentialParameterModel)
                    .where(BitwardenLoginCredentialParameterModel.workflow_id == WorkflowModel.workflow_id)
                    .where(BitwardenLoginCredentialParameterModel.deleted_at.is_(None))
                    .where(
                        or_(
                            BitwardenLoginCredentialParameterModel.key.ilike(search_like, escape="\\"),
                            BitwardenLoginCredentialParameterModel.description.ilike(search_like, escape="\\"),
                        )
                    )
                ),
                # BitwardenSensitiveInformationParameterModel
                exists(
                    select(1)
                    .select_from(BitwardenSensitiveInformationParameterModel)
                    .where(BitwardenSensitiveInformationParameterModel.workflow_id == WorkflowModel.workflow_id)
                    .where(BitwardenSensitiveInformationParameterModel.deleted_at.is_(None))
                    .where(
                        or_(
                            BitwardenSensitiveInformationParameterModel.key.ilike(search_like, escape="\\"),
                            BitwardenSensitiveInformationParameterModel.description.ilike(search_like, escape="\\"),
                        )
                    )
                ),
                # BitwardenCreditCardDataParameterModel
                exists(
                    select(1)
                    .select_from(BitwardenCreditCardDataParameterModel)
                    .where(BitwardenCreditCardDataParameterModel.workflow_id == WorkflowModel.workflow_id)
                    .where(BitwardenCreditCardDataParameterModel.deleted_at.is_(None))
                    .where(
                        or_(
                            BitwardenCreditCardDataParameterModel.key.ilike(search_like, escape="\\"),
                            BitwardenCreditCardDataParameterModel.description.ilike(search_like, escape="\\"),
                        )
                    )
                ),
                # OnePasswordCredentialParameterModel
                exists(
                    select(1)
                    .select_from(OnePasswordCredentialParameterModel)
                    .where(OnePasswordCredentialParameterModel.workflow_id == WorkflowModel.workflow_id)
                    .where(OnePasswordCredentialParameterModel.deleted_at.is_(None))
                    .where(
                        or_(
                            OnePasswordCredentialParameterModel.key.ilike(search_like, escape="\\"),
                            OnePasswordCredentialParameterModel.description.ilike(search_like, escape="\\"),
                        )
                    )
                ),
                # AzureVaultCredentialParameterModel
                exists(
                    select(1)
                    .select_from(AzureVaultCredentialParameterModel)
                    .where(AzureVaultCredentialParameterModel.workflow_id == WorkflowModel.workflow_id)
                    .where(AzureVaultCredentialParameterModel.deleted_at.is_(None))
                    .where(
                        or_(
                            AzureVaultCredentialParameterModel.key.ilike(search_like, escape="\\"),
                            AzureVaultCredentialParameterModel.description.ilike(search_like, escape="\\"),
                        )
                    )
                ),
                # CredentialParameterModel
                exists(
                    select(1)
                    .select_from(CredentialParameterModel)
                    .where(CredentialParameterModel.workflow_id == WorkflowModel.workflow_id)
                    .where(CredentialParameterModel.deleted_at.is_(None))
                    .where(
                        or_(
                            CredentialParameterModel.key.ilike(search_like, escape="\\"),
                            CredentialParameterModel.description.ilike(search_like, escape="\\"),
                        )
                    )
                ),
            ]
            main_query = main_query.where(
                or_(title_like, folder_title_like, workflow_permanent_id_like, or_(*parameter_filters))
            )
        return main_query

    @db_operation("link_workflow_browser_profile_if_unset")
    async def link_workflow_browser_profile_if_unset(
        self, workflow_permanent_id: str, organization_id: str, browser_profile_id: str
    ) -> bool:
        """Atomically set the workflow's picked browser profile only where it is currently unset — the
        virtual-then-real materialization (B3) of a persist-ON no-pick workflow's own auto-profile on its
        first successful engine run. Concurrent-safe: a racing first run either wins the set or no-ops
        (the own auto-profile is a single get-or-create row, so both runs would set the same id). Returns
        True iff this call set at least one row."""
        async with self.Session() as session:
            result = await session.execute(
                update(WorkflowModel)
                .where(WorkflowModel.workflow_permanent_id == workflow_permanent_id)
                .where(WorkflowModel.organization_id == organization_id)
                .where(WorkflowModel.deleted_at.is_(None))
                .where(WorkflowModel.browser_profile_id.is_(None))
                .where(or_(WorkflowModel.created_by.is_(None), WorkflowModel.created_by != EMBER_TEST_WORKFLOW_CREATOR))
                .values(browser_profile_id=browser_profile_id)
            )
            await session.commit()
            return result.rowcount > 0

    @db_operation("update_workflow", expected_errors=(WorkflowPinnedByRunGroup,))
    async def update_workflow(
        self,
        workflow_id: str,
        organization_id: str | None = None,
        title: str | None = None,
        description: str | None = None,
        workflow_definition: dict[str, Any] | None = None,
        version: int | None = None,
        run_with: str | None = None,
        cache_key: str | None = None,
        code_version: int | None | object = _UNSET,
        status: str | None = None,
        import_error: str | None = None,
        proxy_location: ProxyLocationInput | object = _UNSET,
        webhook_callback_url: str | None | object = _UNSET,
        totp_verification_url: str | None | object = _UNSET,
        totp_identifier: str | None | object = _UNSET,
        persist_browser_session: bool | None = None,
        reuse_browser_session: bool | None = None,
        mask_secrets: bool | None = None,
        pin_saved_session_ip: bool | None = None,
        browser_profile_id: str | None | object = _UNSET,
        browser_profile_key: str | None | object = _UNSET,
        model: dict[str, Any] | None | object = _UNSET,
        max_screenshot_scrolling_times: int | None | object = _UNSET,
        max_elapsed_time_minutes: int | None | object = _UNSET,
        extra_http_headers: dict[str, str] | None | object = _UNSET,
        cdp_connect_headers: dict[str, str] | None | object = _UNSET,
        ai_fallback: bool | None = None,
        adaptive_caching: bool | object = _UNSET,
        enable_self_healing: bool | object = _UNSET,
        run_sequentially: bool | None = None,
        sequential_key: str | None | object = _UNSET,
        created_by: str | None | object = _UNSET,
        edited_by: str | None | object = _UNSET,
        edited_for: str | None | object = _UNSET,
        build_source: WorkflowBuildSource | None | object = _UNSET,
        refuse_if_pinned_by_run_group: bool = False,
        requested_by: str | None | object = _UNSET,
    ) -> Workflow:
        async with self.Session() as session:
            get_workflow_query = exclude_deleted(
                select(WorkflowModel).filter_by(workflow_id=workflow_id), WorkflowModel
            )
            if organization_id:
                get_workflow_query = get_workflow_query.filter_by(organization_id=organization_id)
            if refuse_if_pinned_by_run_group:
                get_workflow_query = get_workflow_query.with_for_update()
            if workflow := (await session.scalars(get_workflow_query)).first():
                if refuse_if_pinned_by_run_group:
                    await _refuse_if_pinned_by_run_group(session, workflow_id)
                if title is not None:
                    workflow.title = title
                if description is not None:
                    workflow.description = description
                if workflow_definition is not None:
                    workflow.workflow_definition = with_policy(
                        with_carried_browser_settings(workflow_definition, workflow.workflow_definition),
                        carried_policy(workflow.workflow_definition),
                    )
                if version is not None:
                    workflow.version = version
                if run_with is not None:
                    workflow.run_with = run_with
                if cache_key is not None:
                    workflow.cache_key = cache_key
                if code_version is not _UNSET:
                    workflow.code_version = cast(int | None, code_version)
                if status is not None:
                    workflow.status = status
                if import_error is not None:
                    workflow.import_error = import_error
                if proxy_location is not _UNSET:
                    workflow.proxy_location = serialize_proxy_location(cast(ProxyLocationInput, proxy_location))
                if webhook_callback_url is not _UNSET:
                    workflow.webhook_callback_url = webhook_callback_url
                if totp_verification_url is not _UNSET:
                    workflow.totp_verification_url = cast(str | None, totp_verification_url)
                if totp_identifier is not _UNSET:
                    workflow.totp_identifier = cast(str | None, totp_identifier)
                if persist_browser_session is not None:
                    workflow.persist_browser_session = persist_browser_session
                if reuse_browser_session is not None:
                    workflow.reuse_browser_session = reuse_browser_session
                if mask_secrets is not None:
                    workflow.mask_secrets = mask_secrets
                if pin_saved_session_ip is not None:
                    workflow.pin_saved_session_ip = pin_saved_session_ip
                if browser_profile_id is not _UNSET:
                    workflow.browser_profile_id = cast(str | None, browser_profile_id)
                if browser_profile_key is not _UNSET:
                    workflow.browser_profile_key = cast(str | None, browser_profile_key)
                if model is not _UNSET:
                    workflow.model = model
                if max_screenshot_scrolling_times is not _UNSET:
                    workflow.max_screenshot_scrolling_times = max_screenshot_scrolling_times
                if max_elapsed_time_minutes is not _UNSET:
                    workflow.max_elapsed_time_minutes = max_elapsed_time_minutes
                if extra_http_headers is not _UNSET:
                    workflow.extra_http_headers = extra_http_headers
                if cdp_connect_headers is not _UNSET:
                    workflow.cdp_connect_headers = cdp_connect_headers
                if ai_fallback is not None:
                    workflow.ai_fallback = ai_fallback
                if adaptive_caching is not _UNSET:
                    workflow.adaptive_caching = cast(bool, adaptive_caching)
                if enable_self_healing is not _UNSET:
                    workflow.enable_self_healing = cast(bool, enable_self_healing)
                if run_sequentially is not None:
                    workflow.run_sequentially = run_sequentially
                if sequential_key is not _UNSET:
                    workflow.sequential_key = sequential_key
                if created_by is not _UNSET:
                    workflow.created_by = cast(str | None, created_by)
                if edited_by is not _UNSET:
                    workflow.edited_by = cast(str | None, edited_by)
                    # A restore passes the original row's value back; a new save is stamped from the live request.
                    workflow.edited_for = (
                        _ember_edited_for(workflow.organization_id, workflow.edited_by)
                        if edited_for is _UNSET
                        else cast(str | None, edited_for)
                    )
                if build_source is not _UNSET:
                    workflow.build_source = cast(WorkflowBuildSource | None, build_source)
                if requested_by is not _UNSET or workflow_definition is not None:
                    workflow.requested_by = _save_provenance(workflow.organization_id, requested_by)
                await session.commit()
                await session.refresh(workflow)
                is_template = (
                    await self.is_workflow_template(
                        workflow_permanent_id=workflow.workflow_permanent_id,
                        organization_id=workflow.organization_id,
                    )
                    if organization_id
                    else False
                )
                return convert_to_workflow(
                    workflow,
                    self.debug_enabled,
                    is_template=is_template,
                )
            else:
                raise NotFoundError("Workflow not found")

    @db_operation("update_workflow_dispatch_state_if_latest")
    async def update_workflow_dispatch_state_if_latest(
        self,
        *,
        workflow_id: str,
        workflow_permanent_id: str,
        organization_id: str,
        expected_version: int,
        run_with: str,
        cache_key: str,
        code_version: int,
    ) -> Workflow:
        async with self.Session() as session:
            newer_version_exists = (
                select(WorkflowModel.workflow_id)
                .where(WorkflowModel.workflow_permanent_id == workflow_permanent_id)
                .where(WorkflowModel.organization_id == organization_id)
                .where(WorkflowModel.version > expected_version)
                .where(WorkflowModel.deleted_at.is_(None))
                .where(or_(WorkflowModel.created_by.is_(None), WorkflowModel.created_by != EMBER_TEST_WORKFLOW_CREATOR))
                .exists()
            )
            update_workflow_query = (
                update(WorkflowModel)
                .where(WorkflowModel.workflow_id == workflow_id)
                .where(WorkflowModel.organization_id == organization_id)
                .where(WorkflowModel.workflow_permanent_id == workflow_permanent_id)
                .where(WorkflowModel.version == expected_version)
                .where(WorkflowModel.deleted_at.is_(None))
                .where(~newer_version_exists)
                .values(
                    run_with=run_with,
                    cache_key=cache_key,
                    code_version=code_version,
                )
                .returning(WorkflowModel.workflow_id)
            )
            updated_workflow_id = (await session.execute(update_workflow_query)).scalar_one_or_none()
            if updated_workflow_id is None:
                raise NotFoundError("Workflow not found or no longer latest")

            await session.commit()
            workflow = (
                await session.scalars(
                    exclude_deleted(
                        select(WorkflowModel).filter_by(
                            workflow_id=workflow_id,
                            organization_id=organization_id,
                        ),
                        WorkflowModel,
                    )
                )
            ).one()
            is_template = await self.is_workflow_template(
                workflow_permanent_id=workflow.workflow_permanent_id,
                organization_id=workflow.organization_id,
            )
            return convert_to_workflow(
                workflow,
                self.debug_enabled,
                is_template=is_template,
            )

    @db_operation("update_workflow_dispatch_state_if_latest_with_previous")
    async def update_workflow_dispatch_state_if_latest_with_previous(
        self,
        *,
        workflow_id: str,
        workflow_permanent_id: str,
        organization_id: str,
        expected_version: int,
        run_with: str,
        cache_key: str,
        code_version: int,
    ) -> WorkflowDispatchUpdateResult:
        async with self.Session() as session:
            previous_workflow = (
                await session.scalars(
                    exclude_deleted(
                        select(WorkflowModel)
                        .filter_by(
                            workflow_id=workflow_id,
                            organization_id=organization_id,
                            workflow_permanent_id=workflow_permanent_id,
                            version=expected_version,
                        )
                        .with_for_update(),
                        WorkflowModel,
                    )
                )
            ).first()
            if previous_workflow is None:
                raise NotFoundError("Workflow not found")
            previous_dispatch_state = WorkflowDispatchState(
                run_with=previous_workflow.run_with,
                cache_key=previous_workflow.cache_key,
                code_version=previous_workflow.code_version,
            )

            newer_version_exists = (
                select(WorkflowModel.workflow_id)
                .where(WorkflowModel.workflow_permanent_id == workflow_permanent_id)
                .where(WorkflowModel.organization_id == organization_id)
                .where(WorkflowModel.version > expected_version)
                .where(WorkflowModel.deleted_at.is_(None))
                .where(or_(WorkflowModel.created_by.is_(None), WorkflowModel.created_by != EMBER_TEST_WORKFLOW_CREATOR))
                .exists()
            )
            update_workflow_query = (
                update(WorkflowModel)
                .where(WorkflowModel.workflow_id == workflow_id)
                .where(WorkflowModel.organization_id == organization_id)
                .where(WorkflowModel.workflow_permanent_id == workflow_permanent_id)
                .where(WorkflowModel.version == expected_version)
                .where(WorkflowModel.deleted_at.is_(None))
                .where(~newer_version_exists)
                .values(
                    run_with=run_with,
                    cache_key=cache_key,
                    code_version=code_version,
                )
                .returning(WorkflowModel.workflow_id)
            )
            updated_workflow_id = (await session.execute(update_workflow_query)).scalar_one_or_none()
            if updated_workflow_id is None:
                raise NotFoundError("Workflow not found or no longer latest")

            await session.commit()
            workflow = (
                await session.scalars(
                    exclude_deleted(
                        select(WorkflowModel).filter_by(
                            workflow_id=workflow_id,
                            organization_id=organization_id,
                        ),
                        WorkflowModel,
                    )
                )
            ).one()
            is_template = await self.is_workflow_template(
                workflow_permanent_id=workflow.workflow_permanent_id,
                organization_id=workflow.organization_id,
            )
            return WorkflowDispatchUpdateResult(
                workflow=convert_to_workflow(
                    workflow,
                    self.debug_enabled,
                    is_template=is_template,
                ),
                previous_dispatch_state=previous_dispatch_state,
            )

    @db_operation("restore_workflow_script_dispatch_if_matches")
    async def restore_workflow_script_dispatch_if_matches(
        self,
        *,
        workflow_id: str,
        organization_id: str,
        run_with: str | None,
        cache_key: str | None,
        code_version: int | None,
        current_run_with: str | None,
        current_cache_key: str | None,
        current_code_version: int | None,
    ) -> Workflow | None:
        """Restore script dispatch only if it still matches the deploy write."""
        async with self.Session() as session:
            update_workflow_query = (
                update(WorkflowModel)
                .where(WorkflowModel.workflow_id == workflow_id)
                .where(WorkflowModel.organization_id == organization_id)
                .where(WorkflowModel.deleted_at.is_(None))
                .where(nullable_column_equals(WorkflowModel.run_with, current_run_with))
                .where(nullable_column_equals(WorkflowModel.cache_key, current_cache_key))
                .where(nullable_column_equals(WorkflowModel.code_version, current_code_version))
                .values(
                    run_with=run_with,
                    cache_key=cache_key,
                    code_version=code_version,
                )
                .returning(WorkflowModel.workflow_id)
            )
            updated_workflow_id = (await session.execute(update_workflow_query)).scalar_one_or_none()
            if updated_workflow_id is None:
                await session.commit()
                return None

            await session.commit()
            workflow = (
                await session.scalars(
                    exclude_deleted(select(WorkflowModel).filter_by(workflow_id=workflow_id), WorkflowModel)
                )
            ).one()
            is_template = await self.is_workflow_template(
                workflow_permanent_id=workflow.workflow_permanent_id,
                organization_id=workflow.organization_id,
            )
            return convert_to_workflow(
                workflow,
                self.debug_enabled,
                is_template=is_template,
            )

    @db_operation("update_workflow_and_reconcile_definition_params", expected_errors=(WorkflowPinnedByRunGroup,))
    async def update_workflow_and_reconcile_definition_params(
        self,
        workflow_id: str,
        organization_id: str | None = None,
        title: str | None = None,
        description: str | None = None,
        workflow_definition: WorkflowDefinition | None = None,
        version: int | None = None,
        run_with: str | None = None,
        cache_key: str | None = None,
        code_version: int | None | object = _UNSET,
        status: str | None = None,
        import_error: str | None = None,
        proxy_location: ProxyLocationInput | object = _UNSET,
        webhook_callback_url: str | None | object = _UNSET,
        totp_verification_url: str | None | object = _UNSET,
        totp_identifier: str | None | object = _UNSET,
        persist_browser_session: bool | None = None,
        reuse_browser_session: bool | None = None,
        mask_secrets: bool | None = None,
        pin_saved_session_ip: bool | None = None,
        browser_profile_id: str | None | object = _UNSET,
        browser_profile_key: str | None | object = _UNSET,
        model: dict[str, Any] | None | object = _UNSET,
        max_screenshot_scrolling_times: int | None | object = _UNSET,
        max_elapsed_time_minutes: int | None | object = _UNSET,
        extra_http_headers: dict[str, str] | None | object = _UNSET,
        cdp_connect_headers: dict[str, str] | None | object = _UNSET,
        ai_fallback: bool | None = None,
        adaptive_caching: bool | object = _UNSET,
        enable_self_healing: bool | object = _UNSET,
        run_sequentially: bool | None = None,
        sequential_key: str | None | object = _UNSET,
        created_by: str | None | object = _UNSET,
        edited_by: str | None | object = _UNSET,
        edited_for: str | None | object = _UNSET,
        build_source: WorkflowBuildSource | None | object = _UNSET,
        preserve_completion_contract: bool = True,
        refuse_if_pinned_by_run_group: bool = False,
        requested_by: str | None | object = _UNSET,
    ) -> Workflow:
        """One-session, one-commit update of the workflow row + definition-parameter rows.

        Reconciles ``WorkflowParameter`` and ``OutputParameter`` rows in the
        same session as the JSON dump so those two stay aligned.

        Credential-subclass parameters (``AWSSecretParameter``, ``Bitwarden*``,
        ``CredentialParameter``, ``OnePasswordCredentialParameter``,
        ``AzureVaultCredentialParameter``) and ``ContextParameter`` are
        intentionally out of scope: runtime resolves them off the JSON
        ``workflow_definition`` column (see
        ``WorkflowService._resolve_login_block_browser_profile_id`` which
        reads ``credential_id`` directly off the ``CredentialParameter``
        pydantic instance), not by joining the credential side tables.  The
        side tables remain populated by the YAML create path via
        ``save_workflow_definition_parameters`` and are used for workflow
        search/metadata; in-place edits via this method may leave the
        side-table metadata stale relative to the JSON until the next YAML
        round-trip.  That trade-off is deliberate — the alternative (sync
        every credential subclass's columns on every write) pulls a
        significant amount of orthogonal logic into this path.

        The one exception is which ``credential_id`` each ``CredentialParameter``
        key is bound to: run search dates those bindings by their
        ``credential_parameters`` rows, so they are kept current here.
        """
        async with self.Session() as session:
            get_workflow_query = exclude_deleted(
                select(WorkflowModel).filter_by(workflow_id=workflow_id), WorkflowModel
            )
            if organization_id:
                get_workflow_query = get_workflow_query.filter_by(organization_id=organization_id)
            if refuse_if_pinned_by_run_group:
                get_workflow_query = get_workflow_query.with_for_update()
            workflow = (await session.scalars(get_workflow_query)).first()
            if not workflow:
                raise NotFoundError("Workflow not found")
            if refuse_if_pinned_by_run_group:
                await _refuse_if_pinned_by_run_group(session, workflow_id)

            if title is not None:
                workflow.title = title
            if description is not None:
                workflow.description = description
            # Reconcile first: it mutates parameter IDs to match preserved DB
            # rows, so the subsequent JSON dump carries the canonical IDs.
            if workflow_definition is not None:
                await WorkflowParametersRepository._reconcile_definition_parameters_in_session(
                    session,
                    workflow_id,
                    list(workflow_definition.parameters),
                )
                # Propagate reconciled output-parameter IDs onto block-level
                # `output_parameter` references so the serialized JSON does
                # not depend on caller-side object identity between the
                # top-level parameters list and each block's field.
                _align_block_output_parameters(workflow_definition)
                definition_json = workflow_definition.model_dump(mode="json")
                if preserve_completion_contract:
                    definition_json = with_contract(definition_json, carried_contract(workflow.workflow_definition))
                elif definition_json.get("completion_contract") is None:
                    # An exact Copilot-owned deletion is authoritative. Ordinary rebuilds keep the
                    # default above because their models omit this field without intending a clear.
                    definition_json.pop("completion_contract", None)
                workflow.workflow_definition = with_policy(
                    with_carried_browser_settings(definition_json, workflow.workflow_definition),
                    carried_policy(workflow.workflow_definition),
                )
            if version is not None:
                workflow.version = version
            if run_with is not None:
                workflow.run_with = run_with
            if cache_key is not None:
                workflow.cache_key = cache_key
            if code_version is not _UNSET:
                workflow.code_version = cast(int | None, code_version)
            if status is not None:
                workflow.status = status
            if import_error is not None:
                workflow.import_error = import_error
            if proxy_location is not _UNSET:
                workflow.proxy_location = serialize_proxy_location(cast(ProxyLocationInput, proxy_location))
            if webhook_callback_url is not _UNSET:
                workflow.webhook_callback_url = webhook_callback_url
            if totp_verification_url is not _UNSET:
                workflow.totp_verification_url = cast(str | None, totp_verification_url)
            if totp_identifier is not _UNSET:
                workflow.totp_identifier = cast(str | None, totp_identifier)
            if persist_browser_session is not None:
                workflow.persist_browser_session = persist_browser_session
            if reuse_browser_session is not None:
                workflow.reuse_browser_session = reuse_browser_session
            if mask_secrets is not None:
                workflow.mask_secrets = mask_secrets
            if pin_saved_session_ip is not None:
                workflow.pin_saved_session_ip = pin_saved_session_ip
            if browser_profile_id is not _UNSET:
                workflow.browser_profile_id = cast(str | None, browser_profile_id)
            if browser_profile_key is not _UNSET:
                workflow.browser_profile_key = cast(str | None, browser_profile_key)
            if model is not _UNSET:
                workflow.model = model
            if max_screenshot_scrolling_times is not _UNSET:
                workflow.max_screenshot_scrolling_times = max_screenshot_scrolling_times
            if max_elapsed_time_minutes is not _UNSET:
                workflow.max_elapsed_time_minutes = max_elapsed_time_minutes
            if extra_http_headers is not _UNSET:
                workflow.extra_http_headers = extra_http_headers
            if cdp_connect_headers is not _UNSET:
                workflow.cdp_connect_headers = cdp_connect_headers
            if ai_fallback is not None:
                workflow.ai_fallback = ai_fallback
            if adaptive_caching is not _UNSET:
                workflow.adaptive_caching = cast(bool, adaptive_caching)
            if enable_self_healing is not _UNSET:
                workflow.enable_self_healing = cast(bool, enable_self_healing)
            if run_sequentially is not None:
                workflow.run_sequentially = run_sequentially
            if sequential_key is not _UNSET:
                workflow.sequential_key = sequential_key
            if created_by is not _UNSET:
                workflow.created_by = cast(str | None, created_by)
            if edited_by is not _UNSET:
                workflow.edited_by = cast(str | None, edited_by)
                # A restore passes the original row's value back; a new save is stamped from the live request.
                workflow.edited_for = (
                    _ember_edited_for(workflow.organization_id, workflow.edited_by)
                    if edited_for is _UNSET
                    else cast(str | None, edited_for)
                )
            if build_source is not _UNSET:
                workflow.build_source = cast(WorkflowBuildSource | None, build_source)
            if requested_by is not _UNSET or workflow_definition is not None:
                workflow.requested_by = _save_provenance(workflow.organization_id, requested_by)

            await session.commit()
            await session.refresh(workflow)
            is_template = (
                await self.is_workflow_template(
                    workflow_permanent_id=workflow.workflow_permanent_id,
                    organization_id=workflow.organization_id,
                )
                if organization_id
                else False
            )
            return convert_to_workflow(
                workflow,
                self.debug_enabled,
                is_template=is_template,
            )

    @db_operation("soft_delete_workflow_and_schedules_by_permanent_id", expected_errors=(WorkflowFolderChangedError,))
    async def soft_delete_workflow_and_schedules_by_permanent_id(
        self,
        workflow_permanent_id: str,
        organization_id: str | None = None,
        *,
        expected_folder_assignment: tuple[str, str | None] | None = None,
    ) -> tuple[list[tuple[str, str | None]], str | None]:
        """Soft-delete a workflow and its active schedules in one transaction; returns (schedule id, backend id)."""
        async with self.acquire_workflow_creation_lock(workflow_permanent_id):
            async with self.Session() as session:
                if expected_folder_assignment is not None:
                    expected_workflow_id, expected_folder_id = expected_folder_assignment
                    if expected_workflow_id != workflow_permanent_id:
                        raise WorkflowFolderChangedError("Workflow folder changed during delete; retry the request.")
                    workflow_query = (
                        select(WorkflowModel)
                        .where(WorkflowModel.workflow_permanent_id == workflow_permanent_id)
                        .where(WorkflowModel.deleted_at.is_(None))
                    )
                    if organization_id is not None:
                        workflow_query = workflow_query.where(WorkflowModel.organization_id == organization_id)
                    current_workflow = await session.scalar(
                        workflow_query.order_by(WorkflowModel.version.desc()).limit(1).with_for_update()
                    )
                    if current_workflow is not None and current_workflow.folder_id != expected_folder_id:
                        raise WorkflowFolderChangedError("Workflow folder changed during delete; retry the request.")

                select_query = (
                    select(WorkflowScheduleModel.workflow_schedule_id, WorkflowScheduleModel.backend_schedule_id)
                    .where(WorkflowScheduleModel.workflow_permanent_id == workflow_permanent_id)
                    .where(WorkflowScheduleModel.deleted_at.is_(None))
                )
                if organization_id is not None:
                    select_query = select_query.where(WorkflowScheduleModel.organization_id == organization_id)
                result = await session.execute(select_query)
                deleted_schedules = [(row[0], row[1]) for row in result.all()]
                schedule_ids = [schedule_id for schedule_id, _ in deleted_schedules]

                deleted_at = datetime.now(UTC)
                if schedule_ids:
                    update_schedules_query = (
                        update(WorkflowScheduleModel)
                        .where(WorkflowScheduleModel.workflow_schedule_id.in_(schedule_ids))
                        .values(deleted_at=deleted_at)
                    )
                    await session.execute(update_schedules_query)

                update_workflow_query = (
                    update(WorkflowModel)
                    .where(WorkflowModel.workflow_permanent_id == workflow_permanent_id)
                    .where(WorkflowModel.deleted_at.is_(None))
                )
                if organization_id is not None:
                    update_workflow_query = update_workflow_query.filter_by(organization_id=organization_id)
                workflow_result = await session.execute(
                    update_workflow_query.values(deleted_at=deleted_at).returning(WorkflowModel.workflow_permanent_id)
                )
                deleted_workflow_id = workflow_result.scalars().first()
                recording_delete_query = update(BrowserRecordingModel).where(
                    BrowserRecordingModel.workflow_permanent_id == workflow_permanent_id,
                    BrowserRecordingModel.deleted_at.is_(None),
                )
                if organization_id is not None:
                    recording_delete_query = recording_delete_query.where(
                        BrowserRecordingModel.organization_id == organization_id
                    )
                await session.execute(recording_delete_query.values(deleted_at=deleted_at))
                await session.commit()
                return deleted_schedules, deleted_workflow_id

    @db_operation("add_workflow_template")
    async def add_workflow_template(
        self,
        workflow_permanent_id: str,
        organization_id: str,
    ) -> None:
        """Add a workflow to the templates table."""
        async with self.Session() as session:
            existing = (
                await session.scalars(
                    select(WorkflowTemplateModel)
                    .where(WorkflowTemplateModel.workflow_permanent_id == workflow_permanent_id)
                    .where(WorkflowTemplateModel.organization_id == organization_id)
                )
            ).first()
            if existing:
                if existing.deleted_at is not None:
                    existing.deleted_at = None
                    await session.commit()
                return
            template = WorkflowTemplateModel(
                workflow_permanent_id=workflow_permanent_id,
                organization_id=organization_id,
            )
            session.add(template)
            await session.commit()

    @db_operation("remove_workflow_template")
    async def remove_workflow_template(
        self,
        workflow_permanent_id: str,
        organization_id: str,
    ) -> None:
        """Soft delete a workflow from the templates table."""
        async with self.Session() as session:
            update_deleted_at_query = (
                update(WorkflowTemplateModel)
                .where(WorkflowTemplateModel.workflow_permanent_id == workflow_permanent_id)
                .where(WorkflowTemplateModel.organization_id == organization_id)
                .where(WorkflowTemplateModel.deleted_at.is_(None))
                .values(deleted_at=datetime.now(UTC))
            )
            await session.execute(update_deleted_at_query)
            await session.commit()

    @db_operation("get_org_template_permanent_ids")
    async def get_org_template_permanent_ids(
        self,
        organization_id: str,
        *,
        workflow_permanent_ids: Collection[str] | None = None,
    ) -> set[str]:
        """Get active template IDs for an organization, optionally restricted to the given IDs."""
        if workflow_permanent_ids is not None and not workflow_permanent_ids:
            return set()

        query = (
            select(WorkflowTemplateModel.workflow_permanent_id)
            .where(WorkflowTemplateModel.organization_id == organization_id)
            .where(WorkflowTemplateModel.deleted_at.is_(None))
        )
        if workflow_permanent_ids is not None:
            query = query.where(WorkflowTemplateModel.workflow_permanent_id.in_(workflow_permanent_ids))
        async with self.Session() as session:
            result = await session.scalars(query)
            return set(result.all())

    @db_operation("is_workflow_template")
    async def is_workflow_template(
        self,
        workflow_permanent_id: str,
        organization_id: str,
    ) -> bool:
        """Check if a workflow is marked as a template."""
        async with self.Session() as session:
            result = (
                await session.scalars(
                    select(WorkflowTemplateModel)
                    .where(WorkflowTemplateModel.workflow_permanent_id == workflow_permanent_id)
                    .where(WorkflowTemplateModel.organization_id == organization_id)
                    .where(WorkflowTemplateModel.deleted_at.is_(None))
                )
            ).first()
            return result is not None

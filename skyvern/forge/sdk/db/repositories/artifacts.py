from __future__ import annotations

import datetime
from collections.abc import Collection
from contextlib import nullcontext
from typing import TYPE_CHECKING, Any, Callable

import structlog
from sqlalchemy import Row, String, and_, case, delete, false, func, literal, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.elements import ColumnElement

from skyvern.constants import BROWSER_CELL_DOWNLOAD_ARTIFACT_ID_PREFIX
from skyvern.forge.sdk.artifact.models import Artifact, ArtifactType
from skyvern.forge.sdk.db._error_handling import db_operation
from skyvern.forge.sdk.db.base_repository import BaseRepository
from skyvern.forge.sdk.db.datetime_utils import naive_utc_now, to_naive_utc
from skyvern.forge.sdk.db.models import ActionModel, ArtifactModel, StepModel, TaskModel, WorkflowRunBlockModel
from skyvern.forge.sdk.db.protocols import RunReader
from skyvern.forge.sdk.db.utils import convert_to_artifact
from skyvern.forge.sdk.trace import traced

if TYPE_CHECKING:
    from skyvern.forge.sdk.db.base_alchemy_db import _SessionFactory

LOG = structlog.get_logger()
_LABEL_QUERY_CHUNK = 5000


def _legacy_unbound_download() -> ColumnElement[bool]:
    # Cell IDs carry the observed producer, including NULL. Legacy keys can share their path layout.
    return and_(
        ArtifactModel.run_id.is_(None),
        ~ArtifactModel.artifact_id.startswith(BROWSER_CELL_DOWNLOAD_ARTIFACT_ID_PREFIX, autoescape=True),
    )


def _session_download_scope_filters(
    browser_session_id: str,
    organization_id: str,
    run_started_at: datetime.datetime,
) -> list[ColumnElement[bool]]:
    """Session-scoped DOWNLOAD rows written inside the run's window. The lower bound applies to
    stamped rows too: a canonical download key can name a parent workflow, whose pre-start downloads
    are not this run's."""
    return [
        ArtifactModel.browser_session_id == browser_session_id,
        ArtifactModel.organization_id == organization_id,
        ArtifactModel.artifact_type == ArtifactType.DOWNLOAD,
        ArtifactModel.created_at >= run_started_at,
    ]


def _session_download_filters(
    run_id: str,
    browser_session_id: str,
    organization_id: str,
    run_started_at: datetime.datetime,
) -> list[ColumnElement[bool]]:
    """In-window rows attributable to ``run_id``: the watcher stamped this run as producer, or the
    row is still unbound. The unbound arm is the legacy shape, kept for rows written before
    stamping."""
    return [
        *_session_download_scope_filters(browser_session_id, organization_id, run_started_at),
        or_(ArtifactModel.run_id == run_id, _legacy_unbound_download()),
    ]


def _download_attempt_scope_filter(
    attempt_number: int,
    attempt_started_at: datetime.datetime | None,
) -> ColumnElement[bool]:
    attributed_entity = or_(
        ArtifactModel.task_id.is_not(None),
        ArtifactModel.step_id.is_not(None),
        ArtifactModel.workflow_run_block_id.is_not(None),
    )
    task_attempt = (
        select(1)
        .select_from(TaskModel)
        .where(
            TaskModel.task_id == ArtifactModel.task_id,
            func.coalesce(TaskModel.attempt_number, 1) == attempt_number,
        )
        .exists()
    )
    step_attempt = (
        select(1)
        .select_from(StepModel)
        .join(TaskModel, TaskModel.task_id == StepModel.task_id)
        .where(
            StepModel.step_id == ArtifactModel.step_id,
            func.coalesce(TaskModel.attempt_number, 1) == attempt_number,
        )
        .exists()
    )
    block_attempt = (
        select(1)
        .select_from(WorkflowRunBlockModel)
        .where(
            WorkflowRunBlockModel.workflow_run_block_id == ArtifactModel.workflow_run_block_id,
            func.coalesce(WorkflowRunBlockModel.attempt_number, 1) == attempt_number,
        )
        .exists()
    )
    run_level = (
        false()
        if attempt_started_at is None
        else and_(~attributed_entity, ArtifactModel.created_at >= attempt_started_at)
    )
    touched_since_attempt = (
        false()
        if attempt_started_at is None
        else func.coalesce(ArtifactModel.modified_at, ArtifactModel.created_at) >= attempt_started_at
    )
    return or_(
        touched_since_attempt,
        and_(
            or_(ArtifactModel.task_id.is_not(None), ArtifactModel.step_id.is_not(None)),
            or_(task_attempt, step_attempt),
        ),
        and_(ArtifactModel.workflow_run_block_id.is_not(None), block_attempt),
        run_level,
    )


class ArtifactsRepository(BaseRepository):
    """Database operations for artifact management."""

    def __init__(
        self,
        session_factory: _SessionFactory,
        debug_enabled: bool = False,
        is_retryable_error_fn: Callable[[SQLAlchemyError], bool] | None = None,
        run_reader: RunReader | None = None,
    ) -> None:
        super().__init__(session_factory, debug_enabled, is_retryable_error_fn)
        self._run_reader = run_reader

    @traced(name="skyvern.db.create_artifact")
    @db_operation("create_artifact")
    async def create_artifact(
        self,
        artifact_id: str,
        artifact_type: str,
        uri: str,
        organization_id: str,
        step_id: str | None = None,
        task_id: str | None = None,
        workflow_run_id: str | None = None,
        workflow_run_block_id: str | None = None,
        task_v2_id: str | None = None,
        run_id: str | None = None,
        thought_id: str | None = None,
        ai_suggestion_id: str | None = None,
        checksum: str | None = None,
        file_size: int | None = None,
        browser_session_id: str | None = None,
        configured_name_sha256: str | None = None,
        created_at: datetime.datetime | None = None,
    ) -> Artifact:
        async with self.Session() as session:
            new_artifact = ArtifactModel(
                artifact_id=artifact_id,
                artifact_type=artifact_type,
                uri=uri,
                task_id=task_id,
                step_id=step_id,
                workflow_run_id=workflow_run_id,
                workflow_run_block_id=workflow_run_block_id,
                observer_cruise_id=task_v2_id,
                observer_thought_id=thought_id,
                run_id=run_id,
                ai_suggestion_id=ai_suggestion_id,
                organization_id=organization_id,
                checksum=checksum,
                file_size=file_size,
                browser_session_id=browser_session_id,
                configured_name_sha256=configured_name_sha256,
            )
            if created_at is not None:
                new_artifact.created_at = created_at
            session.add(new_artifact)
            # The flush fills every column default, so the row needs no re-read; convert it before commit expires it.
            await session.flush()
            artifact = convert_to_artifact(new_artifact, self.debug_enabled)
            await session.commit()
            return artifact

    @db_operation("register_observed_session_download", log_errors=False)
    async def register_observed_session_download(
        self,
        *,
        artifact_id: str,
        organization_id: str,
        browser_session_id: str,
        uri: str,
        checksum: str,
        file_size: int,
        run_id: str | None,
        observed_at: datetime.datetime,
        transaction: AsyncSession | None = None,
    ) -> None:
        observed_at = to_naive_utc(observed_at)
        values = {
            "artifact_type": ArtifactType.DOWNLOAD,
            "organization_id": organization_id,
            "browser_session_id": browser_session_id,
            "uri": uri,
            "checksum": checksum,
            "file_size": file_size,
            "run_id": run_id,
            "created_at": observed_at,
        }
        async with nullcontext(transaction) if transaction is not None else self.Session() as session:
            inserted = await session.scalar(
                insert(ArtifactModel)
                .values(artifact_id=artifact_id, modified_at=observed_at, **values)
                .on_conflict_do_nothing(index_elements=[ArtifactModel.artifact_id])
                .returning(ArtifactModel.artifact_id)
            )
            if inserted is None:
                existing = await session.get(ArtifactModel, artifact_id)
                if existing is None or any(getattr(existing, key) != value for key, value in values.items()):
                    raise ValueError("conflicting observed session download")
            if transaction is None:
                await session.commit()

    @db_operation("name_observed_session_download", log_errors=False)
    async def name_observed_session_download(self, artifact: Artifact, *, filename: str, task_id: str) -> str | None:
        """Record the validated name and task on the canonical row without changing its producer or observation time."""
        async with self.Session() as session:
            name = await session.scalar(
                update(ArtifactModel)
                .where(
                    ArtifactModel.artifact_id == artifact.artifact_id,
                    ArtifactModel.organization_id == artifact.organization_id,
                    ArtifactModel.browser_session_id == artifact.browser_session_id,
                    ArtifactModel.artifact_type == ArtifactType.DOWNLOAD,
                    ArtifactModel.run_id.is_not(None),
                    ArtifactModel.run_id == artifact.run_id,
                    ArtifactModel.checksum == artifact.checksum,
                    or_(ArtifactModel.task_id.is_(None), ArtifactModel.task_id == task_id),
                )
                .values(
                    download_filename=func.coalesce(ArtifactModel.download_filename, filename),
                    task_id=task_id,
                    modified_at=ArtifactModel.modified_at,
                )
                .returning(ArtifactModel.download_filename)
            )
            await session.commit()
            return name

    @db_operation("refresh_download_artifact_content")
    async def refresh_download_artifact_content(
        self,
        artifact_id: str,
        organization_id: str,
        checksum: str | None,
        file_size: int | None,
        configured_name_sha256: str | None = None,
    ) -> None:
        # file_size is written unconditionally: a None (size unreadable) is more honest than a
        # fresh checksum paired with the previous content's length.
        granted = configured_name_sha256 if checksum is not None and configured_name_sha256 == checksum else None
        # New content drops the old configured-name stamp in the same write, so returning to old bytes cannot revive it.
        stamp = case(
            (ArtifactModel.checksum == checksum, func.coalesce(granted, ArtifactModel.configured_name_sha256)),
            else_=granted,
        )
        async with self.Session() as session:
            await session.execute(
                update(ArtifactModel)
                .where(
                    ArtifactModel.artifact_id == artifact_id,
                    ArtifactModel.organization_id == organization_id,
                    ArtifactModel.artifact_type == ArtifactType.DOWNLOAD,
                )
                .values(
                    checksum=checksum, file_size=file_size, configured_name_sha256=stamp, modified_at=naive_utc_now()
                )
            )
            await session.commit()

    @db_operation("promote_configured_name")
    async def promote_configured_name(
        self, artifact_id: str, organization_id: str, configured_name_sha256: str
    ) -> None:
        async with self.Session() as session:
            await session.execute(
                update(ArtifactModel)
                .where(
                    ArtifactModel.artifact_id == artifact_id,
                    ArtifactModel.organization_id == organization_id,
                    ArtifactModel.artifact_type == ArtifactType.DOWNLOAD,
                    ArtifactModel.checksum == configured_name_sha256,
                )
                .values(configured_name_sha256=configured_name_sha256)
            )
            await session.commit()

    @db_operation("update_artifact_uri")
    async def update_artifact_uri(
        self,
        artifact_id: str,
        organization_id: str,
        uri: str,
        file_size: int | None = None,
    ) -> Artifact | None:
        # A stamp vouches for the object it was earned at; a moved object starts unproven.
        update_values: dict[str, Any] = {
            "uri": uri,
            "configured_name_sha256": case(
                (ArtifactModel.uri == uri, ArtifactModel.configured_name_sha256), else_=None
            ),
        }
        if file_size is not None:
            update_values["file_size"] = file_size

        async with self.Session() as session:
            query = (
                update(ArtifactModel)
                .where(
                    ArtifactModel.artifact_id == artifact_id,
                    ArtifactModel.organization_id == organization_id,
                )
                .values(**update_values)
                .returning(ArtifactModel)
            )
            artifact = await session.scalar(query)
            if artifact is None:
                return None
            # Read the row before committing: commit expires the instance, and the
            # refetch it would trigger runs outside the async greenlet context.
            converted = convert_to_artifact(artifact, self.debug_enabled)
            await session.commit()
            return converted

    @traced(name="skyvern.db.bulk_create_artifacts")
    @db_operation("bulk_create_artifacts")
    async def bulk_create_artifacts(
        self,
        artifact_models: list[ArtifactModel],
    ) -> list[Artifact]:
        """
        Bulk create multiple artifacts in a single database transaction.

        The commit expires the passed-in models, so read the returned Artifacts, not the models.

        Args:
            artifact_models: List of ArtifactModel instances to insert

        Returns:
            List of created Artifact objects
        """
        if not artifact_models:
            return []

        async with self.Session() as session:
            session.add_all(artifact_models)
            await session.flush()
            artifacts = [convert_to_artifact(artifact, self.debug_enabled) for artifact in artifact_models]
            await session.commit()
            return artifacts

    @db_operation("get_artifacts_for_task_v2")
    async def get_artifacts_for_task_v2(
        self,
        task_v2_id: str,
        organization_id: str | None = None,
        artifact_types: list[ArtifactType] | None = None,
    ) -> list[Artifact]:
        async with self.Session() as session:
            query = (
                select(ArtifactModel)
                .filter_by(observer_cruise_id=task_v2_id)
                .filter_by(organization_id=organization_id)
            )
            if artifact_types:
                query = query.filter(ArtifactModel.artifact_type.in_(artifact_types))

            query = query.order_by(ArtifactModel.created_at)
            if artifacts := (await session.scalars(query)).all():
                return [convert_to_artifact(artifact, self.debug_enabled) for artifact in artifacts]
            else:
                return []

    @db_operation("get_artifacts_for_task_step")
    async def get_artifacts_for_task_step(
        self,
        task_id: str,
        step_id: str,
        organization_id: str | None = None,
    ) -> list[Artifact]:
        async with self.Session() as session:
            if artifacts := (
                await session.scalars(
                    select(ArtifactModel)
                    .filter_by(task_id=task_id)
                    .filter_by(step_id=step_id)
                    .filter_by(organization_id=organization_id)
                    .order_by(ArtifactModel.created_at)
                )
            ).all():
                return [convert_to_artifact(artifact, self.debug_enabled) for artifact in artifacts]
            else:
                return []

    @db_operation("get_artifacts_for_run")
    async def get_artifacts_for_run(
        self,
        run_id: str,
        organization_id: str,
        artifact_types: list[ArtifactType] | None = None,
        group_by_type: bool = False,
        sort_by: str = "created_at",
    ) -> dict[ArtifactType, list[Artifact]] | list[Artifact]:
        """Return artifacts associated with a run.

        Args:
            run_id: The ID of the run to get artifacts for
            organization_id: The ID of the organization that owns the run
            artifact_types: Optional list of artifact types to filter by
            group_by_type: If True, returns a dictionary mapping artifact types to lists of artifacts.
                         If False, returns a flat list of artifacts. Defaults to False.
            sort_by: Field to sort artifacts by. Must be one of: 'created_at', 'step_id', 'task_id'.
                   Defaults to 'created_at'.

        Returns:
            If group_by_type is True, returns a dictionary mapping artifact types to lists of artifacts.
            If group_by_type is False, returns a list of artifacts sorted by the specified field.

        Raises:
            ValueError: If sort_by is not one of the allowed values
        """
        allowed_sort_fields = {"created_at", "step_id", "task_id"}
        if sort_by not in allowed_sort_fields:
            raise ValueError(f"sort_by must be one of {allowed_sort_fields}")
        if self._run_reader is None:
            raise RuntimeError("run_reader dependency not set")
        run = await self._run_reader.get_run(run_id, organization_id=organization_id)

        async with self.Session() as session:
            query = select(ArtifactModel).filter_by(organization_id=organization_id)

            if run:
                # Workflow run — filter by workflow_run_id
                query = query.filter_by(workflow_run_id=run.workflow_run_id)
            elif run_id.startswith("tsk_"):
                # Task run — _run_reader only handles workflow runs,
                # so fall back to filtering by task_id for task-based artifacts
                query = query.filter_by(task_id=run_id)
            else:
                return []

            if artifact_types:
                query = query.filter(ArtifactModel.artifact_type.in_(artifact_types))

            # Apply sorting
            if sort_by == "created_at":
                query = query.order_by(ArtifactModel.created_at)
            elif sort_by == "step_id":
                query = query.order_by(ArtifactModel.step_id, ArtifactModel.created_at)
            elif sort_by == "task_id":
                query = query.order_by(ArtifactModel.task_id, ArtifactModel.created_at)

            # Execute query and convert to Artifact objects
            artifacts = [
                convert_to_artifact(artifact, self.debug_enabled) for artifact in (await session.scalars(query)).all()
            ]

            # Group artifacts by type if requested
            if group_by_type:
                result: dict[ArtifactType, list[Artifact]] = {}
                for artifact in artifacts:
                    if artifact.artifact_type not in result:
                        result[artifact.artifact_type] = []
                    result[artifact.artifact_type].append(artifact)
                return result

            return artifacts

    @db_operation("label_screenshots_with_actions", expected_errors=(Exception,))
    async def label_screenshots_with_actions(self, artifacts: list[Artifact], organization_id: str) -> None:
        screenshots = [
            artifact
            for artifact in artifacts
            if artifact.artifact_type == ArtifactType.SCREENSHOT_ACTION
            and (artifact.task_id or artifact.workflow_run_block_id)
        ]
        if not screenshots:
            return
        # Code block screenshots are saved against the run block; their actions live on the block's container task.
        block_ids = sorted(
            {a.workflow_run_block_id for a in screenshots if not a.task_id and a.workflow_run_block_id is not None}
        )
        async with self.Session() as session:
            block_task_ids: dict[str, str] = {}
            for start in range(0, len(block_ids), _LABEL_QUERY_CHUNK):
                block_rows = await session.execute(
                    select(WorkflowRunBlockModel.workflow_run_block_id, WorkflowRunBlockModel.task_id).where(
                        WorkflowRunBlockModel.organization_id == organization_id,
                        WorkflowRunBlockModel.workflow_run_block_id.in_(block_ids[start : start + _LABEL_QUERY_CHUNK]),
                        WorkflowRunBlockModel.task_id.is_not(None),
                    )
                )
                block_task_ids.update({block_id: task_id for block_id, task_id in block_rows.all()})
            task_ids = sorted(
                {
                    task_id
                    for a in screenshots
                    if (task_id := a.task_id or block_task_ids.get(a.workflow_run_block_id or ""))
                }
            )
            rows: list[Row[tuple[str, str, str, int]]] = []
            for start in range(0, len(task_ids), _LABEL_QUERY_CHUNK):
                rows.extend(
                    (
                        await session.execute(
                            select(
                                ActionModel.screenshot_artifact_id,
                                ActionModel.action_id,
                                ActionModel.action_type,
                                ActionModel.action_order,
                            )
                            .where(
                                ActionModel.organization_id == organization_id,
                                ActionModel.task_id.in_(task_ids[start : start + _LABEL_QUERY_CHUNK]),
                                ActionModel.screenshot_artifact_id.is_not(None),
                            )
                            .order_by(ActionModel.step_order, ActionModel.action_order, ActionModel.created_at)
                        )
                    ).all()
                )
        by_artifact_id: dict[str, Row[tuple[str, str, str, int]]] = {}
        for row in rows:
            by_artifact_id.setdefault(row.screenshot_artifact_id, row)
        for artifact in screenshots:
            row = by_artifact_id.get(artifact.artifact_id)
            if row is None:
                continue
            artifact.action_id = row.action_id
            artifact.action_type = row.action_type
            artifact.action_order = row.action_order

    @db_operation("get_artifact_by_id")
    async def get_artifact_by_id(
        self,
        artifact_id: str,
        organization_id: str,
    ) -> Artifact | None:
        async with self.Session() as session:
            if artifact := (
                await session.scalars(
                    select(ArtifactModel).filter_by(artifact_id=artifact_id).filter_by(organization_id=organization_id)
                )
            ).first():
                return convert_to_artifact(artifact, self.debug_enabled)
            else:
                return None

    async def get_artifact_by_id_no_org(
        self,
        artifact_id: str,
    ) -> Artifact | None:
        """Fetch an artifact by ID without an organization filter.

        Only use this when the caller has already verified authorization through
        an out-of-band mechanism (e.g. a valid HMAC-signed URL).
        """
        async with self.Session() as session:
            if artifact := (await session.scalars(select(ArtifactModel).filter_by(artifact_id=artifact_id))).first():
                return convert_to_artifact(artifact, self.debug_enabled)
            else:
                return None

    @db_operation("get_artifacts_by_ids")
    async def get_artifacts_by_ids(
        self,
        artifact_ids: list[str],
        organization_id: str,
    ) -> list[Artifact]:
        if not artifact_ids:
            return []
        async with self.Session() as session:
            artifacts = (
                await session.scalars(
                    select(ArtifactModel)
                    .filter(ArtifactModel.artifact_id.in_(artifact_ids))
                    .filter_by(organization_id=organization_id)
                )
            ).all()
            return [convert_to_artifact(artifact, self.debug_enabled) for artifact in artifacts]

    @db_operation("get_workflow_status_artifact_locators", log_errors=False)
    async def get_workflow_status_artifact_locators(
        self,
        *,
        organization_id: str,
        workflow_run_id: str,
        task_v2_id: str | None,
        artifact_ids: Collection[str],
        storage_uris: Collection[str],
        include_uri_conflicts: bool = False,
    ) -> list[tuple[str | None, str | None, str | None]]:
        """Resolve requested addresses against host metadata for one workflow and its task artifacts."""
        task_ids = select(TaskModel.task_id).where(
            TaskModel.workflow_run_id == workflow_run_id, TaskModel.organization_id == organization_id
        )
        owners = [
            ArtifactModel.workflow_run_id == workflow_run_id,
            ArtifactModel.run_id == workflow_run_id,
            ArtifactModel.task_id.in_(task_ids),
            ArtifactModel.run_id.in_(task_ids),
        ]
        if task_v2_id is not None:
            owners.extend((ArtifactModel.observer_cruise_id == task_v2_id, ArtifactModel.run_id == task_v2_id))
        scope = (ArtifactModel.organization_id == organization_id, or_(*owners))
        by_id = select(
            ArtifactModel.artifact_id, ArtifactModel.artifact_type, literal(None, type_=String).label("storage_uri")
        ).where(*scope, ArtifactModel.artifact_id.in_(artifact_ids))
        # A raw object URL cannot distinguish duplicate registrations or a member inside a shared bundle.
        by_uri = (
            select(func.min(ArtifactModel.artifact_id), func.min(ArtifactModel.artifact_type), ArtifactModel.uri)
            .where(*scope, ArtifactModel.uri.in_(storage_uris))
            .group_by(ArtifactModel.uri)
        )
        if include_uri_conflicts:
            # A conflicting registration must never be treated as a rowless object.
            unique = and_(func.count() == 1, func.count(ArtifactModel.bundle_key) == 0)
            by_uri = by_uri.with_only_columns(
                case((unique, func.min(ArtifactModel.artifact_id))),
                func.min(ArtifactModel.artifact_type),
                ArtifactModel.uri,
            )
        else:
            by_uri = by_uri.where(ArtifactModel.bundle_key.is_(None)).having(func.count() == 1)
        async with self.Session() as session:
            rows = (await session.execute(by_id.union_all(by_uri))).tuples().all()
            return [(artifact_id, artifact_type, storage_uri) for artifact_id, artifact_type, storage_uri in rows]

    @db_operation("get_artifacts_by_entity_id")
    async def get_artifacts_by_entity_id(
        self,
        *,
        organization_id: str | None,
        artifact_type: ArtifactType | None = None,
        artifact_types: list[ArtifactType] | None = None,
        task_id: str | None = None,
        step_id: str | None = None,
        workflow_run_id: str | None = None,
        workflow_run_block_id: str | None = None,
        thought_id: str | None = None,
        task_v2_id: str | None = None,
        limit: int | None = None,
        include_legacy_null_org: bool = True,
    ) -> list[Artifact]:
        async with self.Session() as session:
            # Build base query
            query = select(ArtifactModel)

            if artifact_type is not None:
                query = query.filter_by(artifact_type=artifact_type)
            if artifact_types is not None:
                query = query.filter(ArtifactModel.artifact_type.in_(artifact_types))
            if task_id is not None:
                query = query.filter_by(task_id=task_id)
            if step_id is not None:
                query = query.filter_by(step_id=step_id)
            if workflow_run_id is not None:
                query = query.filter_by(workflow_run_id=workflow_run_id)
            if workflow_run_block_id is not None:
                query = query.filter_by(workflow_run_block_id=workflow_run_block_id)
            if thought_id is not None:
                query = query.filter_by(observer_thought_id=thought_id)
            if task_v2_id is not None:
                query = query.filter_by(observer_cruise_id=task_v2_id)
            if organization_id is not None:
                if include_legacy_null_org:
                    # Backward compatibility: old artifact rows were stored with organization_id NULL.
                    # Only safe when the entity id is already trusted to belong to the caller's org.
                    query = query.filter(
                        or_(ArtifactModel.organization_id == organization_id, ArtifactModel.organization_id.is_(None))
                    )
                else:
                    query = query.filter(ArtifactModel.organization_id == organization_id)

            query = query.order_by(ArtifactModel.created_at.desc())

            if limit is not None:
                query = query.limit(limit)

            artifacts = (await session.scalars(query)).all()
            LOG.debug("Artifacts fetched", count=len(artifacts))
            return [convert_to_artifact(a, self.debug_enabled) for a in artifacts]

    @db_operation("get_artifact_by_entity_id")
    async def get_artifact_by_entity_id(
        self,
        *,
        artifact_type: ArtifactType,
        organization_id: str,
        task_id: str | None = None,
        step_id: str | None = None,
        workflow_run_id: str | None = None,
        workflow_run_block_id: str | None = None,
        thought_id: str | None = None,
        task_v2_id: str | None = None,
    ) -> Artifact | None:
        artifacts = await self.get_artifacts_by_entity_id(
            organization_id=organization_id,
            artifact_type=artifact_type,
            task_id=task_id,
            step_id=step_id,
            workflow_run_id=workflow_run_id,
            workflow_run_block_id=workflow_run_block_id,
            thought_id=thought_id,
            task_v2_id=task_v2_id,
            limit=1,
        )
        return artifacts[0] if artifacts else None

    @db_operation("get_artifact")
    async def get_artifact(
        self,
        task_id: str,
        step_id: str,
        artifact_type: ArtifactType,
        organization_id: str | None = None,
    ) -> Artifact | None:
        async with self.Session() as session:
            artifact = (
                await session.scalars(
                    select(ArtifactModel)
                    .filter_by(task_id=task_id)
                    .filter_by(step_id=step_id)
                    .filter_by(organization_id=organization_id)
                    .filter_by(artifact_type=artifact_type)
                    .order_by(ArtifactModel.created_at.desc())
                )
            ).first()
            if artifact:
                return convert_to_artifact(artifact, self.debug_enabled)
            return None

    @db_operation("find_download_artifact")
    async def find_download_artifact(
        self,
        organization_id: str,
        run_id: str,
        uri: str,
    ) -> Artifact | None:
        """Return the existing DOWNLOAD artifact for ``(run_id, uri)`` if any.

        Used by :meth:`ArtifactManager.create_download_artifact` to stay
        idempotent: repeated saves of the same file in the same run (e.g.
        within a loop block iteration) must reuse the existing artifact_id
        so downstream URL-based dedup keeps seeing a stable URL.
        """
        async with self.Session() as session:
            artifact = (
                await session.scalars(
                    select(ArtifactModel)
                    .filter(ArtifactModel.run_id == run_id)
                    .filter(ArtifactModel.artifact_type == ArtifactType.DOWNLOAD)
                    .filter(ArtifactModel.organization_id == organization_id)
                    .filter(ArtifactModel.uri == uri)
                    .order_by(ArtifactModel.created_at.desc())
                )
            ).first()
            if artifact:
                return convert_to_artifact(artifact, self.debug_enabled)
            return None

    @db_operation("list_artifacts_for_run_by_type")
    async def list_artifacts_for_run_by_type(
        self,
        run_id: str,
        organization_id: str,
        artifact_type: ArtifactType,
    ) -> list[Artifact]:
        """List all artifacts for a run filtered by type, using the dedicated ``run_id`` column.

        Unlike :meth:`get_artifacts_for_run` this does not consult a ``RunReader`` —
        it filters directly on the partial index ``ix_artifacts_run_id_partial`` and
        returns the rows ordered by creation time; the artifact id only breaks ties, so
        every read enumerates equal timestamps the same way.
        """
        async with self.Session() as session:
            artifacts = (
                await session.scalars(
                    select(ArtifactModel)
                    .filter(ArtifactModel.run_id == run_id)
                    .filter(ArtifactModel.artifact_type == artifact_type)
                    .filter(ArtifactModel.organization_id == organization_id)
                    .order_by(ArtifactModel.created_at, ArtifactModel.artifact_id)
                )
            ).all()
            return [convert_to_artifact(a, self.debug_enabled) for a in artifacts]

    @db_operation("list_download_artifacts_for_attempt")
    async def list_download_artifacts_for_attempt(
        self,
        run_id: str,
        organization_id: str,
        attempt_number: int,
        attempt_started_at: datetime.datetime | None,
    ) -> list[Artifact]:
        """List DOWNLOAD artifacts attributable to one workflow-run attempt.

        Task, step, and workflow-block artifacts use their stamped attempt number (with NULL
        retaining the legacy attempt-one meaning). Artifacts without one of those attributions
        are run-level rows and use the attempt start as their lower time bound.
        """
        async with self.Session() as session:
            artifacts = (
                await session.scalars(
                    select(ArtifactModel)
                    .where(
                        ArtifactModel.run_id == run_id,
                        ArtifactModel.organization_id == organization_id,
                        ArtifactModel.artifact_type == ArtifactType.DOWNLOAD,
                        _download_attempt_scope_filter(attempt_number, attempt_started_at),
                    )
                    .order_by(ArtifactModel.created_at)
                )
            ).all()
            return [convert_to_artifact(a, self.debug_enabled) for a in artifacts]

    @db_operation("find_artifact_for_browser_session")
    async def find_artifact_for_browser_session(
        self,
        organization_id: str,
        browser_session_id: str,
        uri: str,
        artifact_type: ArtifactType,
    ) -> Artifact | None:
        """Return the existing artifact row for ``(browser_session_id, uri)`` if any.

        Used by :meth:`ArtifactManager.create_browser_session_download_artifact`
        to stay idempotent: the watcher fires repeatedly as a downloaded file
        grows, so we look up the existing row before inserting.
        """
        async with self.Session() as session:
            artifact = (
                await session.scalars(
                    select(ArtifactModel)
                    .filter(ArtifactModel.browser_session_id == browser_session_id)
                    .filter(ArtifactModel.artifact_type == artifact_type)
                    .filter(ArtifactModel.organization_id == organization_id)
                    .filter(ArtifactModel.uri == uri)
                    .order_by(ArtifactModel.created_at.desc())
                )
            ).first()
            if artifact:
                return convert_to_artifact(artifact, self.debug_enabled)
            return None

    @db_operation("list_artifacts_for_browser_session_by_type")
    async def list_artifacts_for_browser_session_by_type(
        self,
        browser_session_id: str,
        organization_id: str,
        artifact_type: ArtifactType,
    ) -> list[Artifact]:
        """List all artifacts for a browser session filtered by type.

        Filters directly on the partial index ``ix_artifacts_browser_session_id_partial``
        and returns the rows ordered by creation time. Used by the
        ``GET /v1/browser_sessions/{id}`` read path.
        """
        async with self.Session() as session:
            artifacts = (
                await session.scalars(
                    select(ArtifactModel)
                    .filter(ArtifactModel.browser_session_id == browser_session_id)
                    .filter(ArtifactModel.artifact_type == artifact_type)
                    .filter(ArtifactModel.organization_id == organization_id)
                    .order_by(ArtifactModel.created_at)
                )
            ).all()
            return [convert_to_artifact(a, self.debug_enabled) for a in artifacts]

    @db_operation("list_artifacts_for_browser_sessions")
    async def list_artifacts_for_browser_sessions(
        self,
        browser_session_ids: Collection[str],
        organization_id: str,
        artifact_types: Collection[ArtifactType],
    ) -> list[Artifact]:
        """``list_artifacts_for_browser_session_by_type`` for several sessions and types in one query."""
        if not browser_session_ids:
            return []
        async with self.Session() as session:
            artifacts = (
                await session.scalars(
                    select(ArtifactModel)
                    .filter(ArtifactModel.browser_session_id.in_(browser_session_ids))
                    .filter(ArtifactModel.artifact_type.in_(artifact_types))
                )
            ).all()
            # An organization filter in the query can make the planner scan the entire organization index range
            # when the list contains many session IDs.
            own = [
                convert_to_artifact(a, self.debug_enabled) for a in artifacts if a.organization_id == organization_id
            ]
            # The database can swap rows with equal timestamps when it sorts a whole page. This stable sort cannot.
            return sorted(own, key=lambda artifact: artifact.created_at)

    @db_operation("list_artifacts_for_browser_session_by_type_after")
    async def list_artifacts_for_browser_session_by_type_after(
        self,
        *,
        browser_session_id: str,
        organization_id: str,
        artifact_type: ArtifactType,
        created_after: datetime.datetime | None,
        artifact_id_after: str | None,
        limit: int,
    ) -> list[Artifact]:
        """Return a bounded creation-ordered page after an optional stable cursor."""
        async with self.Session() as session:
            query = (
                select(ArtifactModel)
                .filter(ArtifactModel.browser_session_id == browser_session_id)
                .filter(ArtifactModel.artifact_type == artifact_type)
                .filter(ArtifactModel.organization_id == organization_id)
            )
            if created_after is not None and artifact_id_after is not None:
                query = query.filter(
                    or_(
                        ArtifactModel.created_at > created_after,
                        and_(
                            ArtifactModel.created_at == created_after,
                            ArtifactModel.artifact_id > artifact_id_after,
                        ),
                    )
                )
            artifacts = (
                await session.scalars(query.order_by(ArtifactModel.created_at, ArtifactModel.artifact_id).limit(limit))
            ).all()
            return [convert_to_artifact(artifact, self.debug_enabled) for artifact in artifacts]

    @db_operation("claim_session_download_artifacts_for_run")
    async def claim_session_download_artifacts_for_run(
        self,
        run_id: str,
        browser_session_id: str,
        organization_id: str,
        run_started_at: datetime.datetime,
        excluded_uris: list[str] | None = None,
    ) -> int:
        """Reconcile in-window session-scoped DOWNLOAD rows the watcher left unbound onto ``run_id``,
        returning the number updated. Idempotent: an already-stamped row is never re-stamped, so a
        retry after success is a no-op."""
        async with self.Session() as session:
            query = (
                update(ArtifactModel)
                .where(*_session_download_scope_filters(browser_session_id, organization_id, run_started_at))
                .where(_legacy_unbound_download())
            )
            if excluded_uris:
                query = query.where(ArtifactModel.uri.not_in(excluded_uris))
            result = await session.execute(query.values(run_id=run_id))
            await session.commit()
            return result.rowcount or 0

    @db_operation("bind_session_download_artifact_producer")
    async def bind_session_download_artifact_producer(
        self,
        artifact_id: str,
        organization_id: str,
        run_id: str,
    ) -> bool:
        """Fill an unbound row's producing run. Never re-stamps: the watcher re-uploads a download as
        it grows, and a later observation can fall after the session changed hands."""
        async with self.Session() as session:
            result = await session.execute(
                update(ArtifactModel)
                .where(ArtifactModel.artifact_id == artifact_id)
                .where(ArtifactModel.organization_id == organization_id)
                .where(ArtifactModel.artifact_type == ArtifactType.DOWNLOAD)
                .where(_legacy_unbound_download())
                .values(run_id=run_id)
            )
            await session.commit()
            return bool(result.rowcount)

    @db_operation("list_session_download_artifact_ids_for_run")
    async def list_session_download_artifact_ids_for_run(
        self,
        run_id: str,
        browser_session_id: str,
        organization_id: str,
        run_started_at: datetime.datetime,
        attempt_number: int | None = None,
    ) -> set[str]:
        """Ids of the session-scoped DOWNLOAD artifacts attributable to this run, both stamped and
        still-unbound in-window rows, so a grader reading before the claim is not short. Ids rather
        than a count because a caller combining this with a run-scoped read would double-count."""
        filters = _session_download_filters(run_id, browser_session_id, organization_id, run_started_at)
        if attempt_number is not None:
            filters.append(_download_attempt_scope_filter(attempt_number, run_started_at))
        async with self.Session() as session:
            result = await session.scalars(select(ArtifactModel.artifact_id).where(*filters))
            return set(result.all())

    @db_operation("delete_artifact_for_browser_session")
    async def delete_artifact_for_browser_session(
        self,
        organization_id: str,
        browser_session_id: str,
        uri: str,
        artifact_type: ArtifactType,
    ) -> int:
        """Delete the artifact row for ``(browser_session_id, uri)`` if any.

        Mirror of :meth:`find_artifact_for_browser_session` for the watcher's
        ``Change.deleted`` path: when the user/browser removes a downloaded
        file we drop the row too, otherwise the next API read would return a
        signed URL pointing at a deleted S3 object.

        Returns the number of rows removed (0 or 1). Safe to call when no row
        exists.
        """
        async with self.Session() as session:
            result = await session.execute(
                delete(ArtifactModel)
                .where(ArtifactModel.browser_session_id == browser_session_id)
                .where(ArtifactModel.organization_id == organization_id)
                .where(ArtifactModel.artifact_type == artifact_type)
                .where(ArtifactModel.uri == uri)
            )
            await session.commit()
            return result.rowcount or 0

    @db_operation("get_artifact_for_run")
    async def get_artifact_for_run(
        self,
        run_id: str,
        artifact_type: ArtifactType,
        organization_id: str | None = None,
    ) -> Artifact | None:
        async with self.Session() as session:
            artifact = (
                await session.scalars(
                    select(ArtifactModel)
                    .filter(ArtifactModel.run_id == run_id)
                    .filter(ArtifactModel.artifact_type == artifact_type)
                    .filter(ArtifactModel.organization_id == organization_id)
                    .order_by(ArtifactModel.created_at.desc())
                    .limit(1)
                )
            ).first()
            if artifact:
                return convert_to_artifact(artifact, self.debug_enabled)
            return None

    @db_operation("get_latest_artifact")
    async def get_latest_artifact(
        self,
        task_id: str,
        step_id: str | None = None,
        artifact_types: list[ArtifactType] | None = None,
        organization_id: str | None = None,
    ) -> Artifact | None:
        artifacts = await self.get_latest_n_artifacts(
            task_id=task_id,
            step_id=step_id,
            artifact_types=artifact_types,
            organization_id=organization_id,
            n=1,
        )
        if artifacts:
            return artifacts[0]
        return None

    @db_operation("get_latest_n_artifacts")
    async def get_latest_n_artifacts(
        self,
        task_id: str,
        step_id: str | None = None,
        artifact_types: list[ArtifactType] | None = None,
        organization_id: str | None = None,
        n: int = 1,
    ) -> list[Artifact] | None:
        async with self.Session() as session:
            artifact_query = select(ArtifactModel).filter_by(task_id=task_id)
            if organization_id:
                artifact_query = artifact_query.filter_by(organization_id=organization_id)
            if step_id:
                artifact_query = artifact_query.filter_by(step_id=step_id)
            if artifact_types:
                artifact_query = artifact_query.filter(ArtifactModel.artifact_type.in_(artifact_types))

            artifacts = (await session.scalars(artifact_query.order_by(ArtifactModel.created_at.desc()))).fetchmany(n)
            if artifacts:
                return [convert_to_artifact(artifact, self.debug_enabled) for artifact in artifacts]
            return None

    @db_operation("get_latest_artifact_per_task_ids")
    async def get_latest_artifact_per_task_ids(
        self,
        task_ids: list[str],
        artifact_types: list[ArtifactType],
        organization_id: str | None = None,
    ) -> list[Artifact]:
        """One DISTINCT ON (task_id) query returns the latest artifact per task; avoids the N+1 per-task fetch loop."""
        if not task_ids:
            return []
        async with self.Session() as session:
            query = (
                select(ArtifactModel)
                .distinct(ArtifactModel.task_id)
                .where(
                    ArtifactModel.task_id.in_(task_ids),
                    ArtifactModel.artifact_type.in_(artifact_types),
                )
                .order_by(ArtifactModel.task_id, ArtifactModel.created_at.desc())
            )
            if organization_id is not None:
                query = query.where(
                    or_(ArtifactModel.organization_id == organization_id, ArtifactModel.organization_id.is_(None))
                )
            artifacts = (await session.scalars(query)).all()
            return [convert_to_artifact(a, self.debug_enabled) for a in artifacts]

    @db_operation("delete_task_artifacts")
    async def delete_task_artifacts(self, organization_id: str, task_id: str) -> None:
        async with self.Session() as session:
            # delete artifacts by filtering organization_id and task_id
            stmt = delete(ArtifactModel).where(
                and_(
                    ArtifactModel.organization_id == organization_id,
                    ArtifactModel.task_id == task_id,
                )
            )
            await session.execute(stmt)
            await session.commit()

    @db_operation("delete_artifacts_by_ids")
    async def delete_artifacts_by_ids(self, *, organization_id: str, artifact_ids: list[str]) -> None:
        if not artifact_ids:
            return

        async with self.Session() as session:
            stmt = delete(ArtifactModel).where(
                and_(
                    ArtifactModel.organization_id == organization_id,
                    ArtifactModel.artifact_id.in_(artifact_ids),
                )
            )
            await session.execute(stmt)
            await session.commit()

    @db_operation("delete_task_v2_artifacts")
    async def delete_task_v2_artifacts(self, task_v2_id: str, organization_id: str | None = None) -> None:
        async with self.Session() as session:
            stmt = delete(ArtifactModel).where(
                and_(
                    ArtifactModel.observer_cruise_id == task_v2_id,
                    ArtifactModel.organization_id == organization_id,
                )
            )
            await session.execute(stmt)
            await session.commit()

    @db_operation("update_action_screenshot_artifact_id")
    async def update_action_screenshot_artifact_id(
        self, *, organization_id: str, action_id: str, screenshot_artifact_id: str
    ) -> None:
        # Column-only: hydrate_action lets a non-null action_json value win, so this is visible to a
        # hydrated read only because the row is created before its screenshot id exists.
        async with self.Session() as session:
            await session.execute(
                update(ActionModel)
                .where(ActionModel.action_id == action_id, ActionModel.organization_id == organization_id)
                .values(screenshot_artifact_id=screenshot_artifact_id)
            )
            await session.commit()

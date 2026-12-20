from __future__ import annotations

from datetime import datetime, timezone
from typing import TYPE_CHECKING, Callable, NamedTuple

from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import SQLAlchemyError

from skyvern.forge import app
from skyvern.forge.sdk.db._error_handling import db_operation
from skyvern.forge.sdk.db.base_repository import BaseRepository
from skyvern.forge.sdk.db.models import BrowserRecordingModel, FolderModel, WorkflowModel, WorkflowScheduleModel
from skyvern.forge.sdk.db.protocols import WorkflowReader
from skyvern.forge.sdk.db.utils import convert_to_workflow, escape_like_term
from skyvern.forge.sdk.services.request_principal import get_request_principal
from skyvern.forge.sdk.workflow.models.workflow import Workflow

if TYPE_CHECKING:
    from skyvern.forge.sdk.db.base_alchemy_db import _SessionFactory


class SoftDeletedFolder(NamedTuple):
    """What a folder delete removed; each schedule is a (schedule id, backend schedule id) pair."""

    workflow_permanent_ids: list[str]
    deleted_schedules: list[tuple[str, str | None]]


class FolderWorkflowSetChangedError(ValueError):
    """The folder's workflow membership changed after a caller authorized its cascade."""


class FoldersRepository(BaseRepository):
    """Database operations for folder management."""

    def __init__(
        self,
        session_factory: _SessionFactory,
        debug_enabled: bool = False,
        is_retryable_error_fn: Callable[[SQLAlchemyError], bool] | None = None,
        workflow_reader: WorkflowReader | None = None,
    ) -> None:
        super().__init__(session_factory, debug_enabled, is_retryable_error_fn)
        self._workflow_reader = workflow_reader

    @db_operation("create_folder")
    async def create_folder(
        self,
        organization_id: str,
        title: str,
        description: str | None = None,
    ) -> FolderModel:
        """Create a new folder."""
        async with self.Session() as session:
            folder = FolderModel(
                organization_id=organization_id,
                title=title,
                description=description,
            )
            session.add(folder)
            await session.flush()
            await app.AGENT_FUNCTION.on_folder_created(session, folder, get_request_principal())
            await session.commit()
            await session.refresh(folder)
            return folder

    @db_operation("get_folders")
    async def get_folders(
        self,
        organization_id: str,
        page: int = 1,
        page_size: int = 10,
        search_query: str | None = None,
    ) -> list[FolderModel]:
        """Get all folders for an organization with pagination and optional search."""
        accessible_folder_ids = await app.AGENT_FUNCTION.accessible_workflow_folder_ids(get_request_principal())
        async with self.Session() as session:
            stmt = (
                select(FolderModel).filter_by(organization_id=organization_id).filter(FolderModel.deleted_at.is_(None))
            )
            if accessible_folder_ids is not None:
                stmt = stmt.where(FolderModel.folder_id.in_(accessible_folder_ids))

            if search_query:
                search_pattern = f"%{escape_like_term(search_query)}%"
                stmt = stmt.filter(
                    or_(
                        FolderModel.title.ilike(search_pattern, escape="\\"),
                        FolderModel.description.ilike(search_pattern, escape="\\"),
                    )
                )

            stmt = stmt.order_by(FolderModel.modified_at.desc())
            stmt = stmt.offset((page - 1) * page_size).limit(page_size)

            result = await session.execute(stmt)
            return list(result.scalars().all())

    @db_operation("get_folder")
    async def get_folder(
        self,
        folder_id: str,
        organization_id: str,
    ) -> FolderModel | None:
        """Get a folder by ID."""
        async with self.Session() as session:
            stmt = (
                select(FolderModel)
                .filter_by(folder_id=folder_id, organization_id=organization_id)
                .filter(FolderModel.deleted_at.is_(None))
            )
            result = await session.execute(stmt)
            return result.scalar_one_or_none()

    @db_operation("update_folder")
    async def update_folder(
        self,
        folder_id: str,
        organization_id: str,
        title: str | None = None,
        description: str | None = None,
    ) -> FolderModel | None:
        """Update a folder's title or description."""
        async with self.Session() as session:
            stmt = (
                select(FolderModel)
                .filter_by(folder_id=folder_id, organization_id=organization_id)
                .filter(FolderModel.deleted_at.is_(None))
            )
            result = await session.execute(stmt)
            folder = result.scalar_one_or_none()
            if not folder:
                return None

            if title is not None:
                folder.title = title
            if description is not None:
                folder.description = description

            folder.modified_at = datetime.now(timezone.utc)
            await session.commit()
            await session.refresh(folder)
            return folder

    @db_operation("get_workflow_permanent_ids_in_folder")
    async def get_workflow_permanent_ids_in_folder(
        self,
        folder_id: str,
        organization_id: str,
    ) -> list[str]:
        """Get workflow permanent IDs (latest versions only) in a folder."""
        async with self.Session() as session:
            # Subquery to get the latest version for each workflow
            subquery = (
                select(
                    WorkflowModel.organization_id,
                    WorkflowModel.workflow_permanent_id,
                    func.max(WorkflowModel.version).label("max_version"),
                )
                .where(WorkflowModel.organization_id == organization_id)
                .where(WorkflowModel.deleted_at.is_(None))
                .group_by(
                    WorkflowModel.organization_id,
                    WorkflowModel.workflow_permanent_id,
                )
                .subquery()
            )

            # Get workflow_permanent_ids where the latest version is in this folder
            stmt = (
                select(WorkflowModel.workflow_permanent_id)
                .join(
                    subquery,
                    (WorkflowModel.organization_id == subquery.c.organization_id)
                    & (WorkflowModel.workflow_permanent_id == subquery.c.workflow_permanent_id)
                    & (WorkflowModel.version == subquery.c.max_version),
                )
                .where(WorkflowModel.folder_id == folder_id)
            )
            result = await session.execute(stmt)
            return list(result.scalars().all())

    @db_operation("soft_delete_folder", expected_errors=(FolderWorkflowSetChangedError,))
    async def soft_delete_folder(
        self,
        folder_id: str,
        organization_id: str,
        delete_workflows: bool = False,
        *,
        expected_workflow_permanent_ids: set[str] | None = None,
    ) -> SoftDeletedFolder | None:
        """Soft delete a folder, its workflows and their schedules in one transaction; None when there is no folder."""
        async with self.Session() as session:
            # Check if folder exists
            folder_stmt = (
                select(FolderModel)
                .filter_by(folder_id=folder_id, organization_id=organization_id)
                .filter(FolderModel.deleted_at.is_(None))
                # Keep both delete modes in the folder -> workflow lock order used by workflow writers.
                .with_for_update()
            )
            folder_result = await session.execute(folder_stmt)
            folder = folder_result.scalar_one_or_none()
            if not folder:
                return None

            now = datetime.now(timezone.utc).replace(tzinfo=None)
            workflow_permanent_ids: list[str] = []
            deleted_schedules: list[tuple[str, str | None]] = []
            # If delete_workflows is True, delete all workflows in the folder
            if delete_workflows:
                # Get workflow permanent IDs in the folder (inline logic)
                subquery = (
                    select(
                        WorkflowModel.organization_id,
                        WorkflowModel.workflow_permanent_id,
                        func.max(WorkflowModel.version).label("max_version"),
                    )
                    .where(WorkflowModel.organization_id == organization_id)
                    .where(WorkflowModel.deleted_at.is_(None))
                    .group_by(
                        WorkflowModel.organization_id,
                        WorkflowModel.workflow_permanent_id,
                    )
                    .subquery()
                )

                workflow_permanent_ids_stmt = (
                    select(WorkflowModel.workflow_permanent_id)
                    .join(
                        subquery,
                        (WorkflowModel.organization_id == subquery.c.organization_id)
                        & (WorkflowModel.workflow_permanent_id == subquery.c.workflow_permanent_id)
                        & (WorkflowModel.version == subquery.c.max_version),
                    )
                    .where(WorkflowModel.folder_id == folder_id)
                    .with_for_update(of=WorkflowModel)
                )
                result = await session.execute(workflow_permanent_ids_stmt)
                workflow_permanent_ids = list(result.scalars().all())
                if expected_workflow_permanent_ids is not None and set(workflow_permanent_ids) != (
                    expected_workflow_permanent_ids
                ):
                    raise FolderWorkflowSetChangedError("Folder workflows changed during delete; retry the request.")

                # Soft delete all workflows with these permanent IDs in a single bulk update
                if workflow_permanent_ids:
                    await session.execute(
                        update(BrowserRecordingModel)
                        .where(BrowserRecordingModel.workflow_permanent_id.in_(workflow_permanent_ids))
                        .where(BrowserRecordingModel.organization_id == organization_id)
                        .where(BrowserRecordingModel.deleted_at.is_(None))
                        .values(deleted_at=now)
                    )
                    update_workflows_query = (
                        update(WorkflowModel)
                        .where(WorkflowModel.workflow_permanent_id.in_(workflow_permanent_ids))
                        .where(WorkflowModel.organization_id == organization_id)
                        .where(WorkflowModel.deleted_at.is_(None))
                        .values(deleted_at=now)
                    )
                    await session.execute(update_workflows_query)
                    schedules_result = await session.execute(
                        update(WorkflowScheduleModel)
                        .where(WorkflowScheduleModel.workflow_permanent_id.in_(workflow_permanent_ids))
                        .where(WorkflowScheduleModel.organization_id == organization_id)
                        .where(WorkflowScheduleModel.deleted_at.is_(None))
                        .values(deleted_at=now)
                        .returning(
                            WorkflowScheduleModel.workflow_schedule_id, WorkflowScheduleModel.backend_schedule_id
                        )
                    )
                    deleted_schedules = [(row[0], row[1]) for row in schedules_result.all()]
            else:
                # Just remove folder_id from all workflows in this folder
                update_workflows_query = (
                    update(WorkflowModel)
                    .where(WorkflowModel.folder_id == folder_id)
                    .where(WorkflowModel.organization_id == organization_id)
                    .values(folder_id=None, modified_at=now)
                )
                await session.execute(update_workflows_query)

            # Soft delete the folder
            folder.deleted_at = now
            await session.commit()
            return SoftDeletedFolder(workflow_permanent_ids, deleted_schedules)

    @db_operation("get_folder_workflow_count")
    async def get_folder_workflow_count(
        self,
        folder_id: str,
        organization_id: str,
    ) -> int:
        """Get the count of workflows (latest versions only) in a folder."""
        async with self.Session() as session:
            # Subquery to get the latest version for each workflow (same pattern as get_workflows_by_organization_id)
            subquery = (
                select(
                    WorkflowModel.organization_id,
                    WorkflowModel.workflow_permanent_id,
                    func.max(WorkflowModel.version).label("max_version"),
                )
                .where(WorkflowModel.organization_id == organization_id)
                .where(WorkflowModel.deleted_at.is_(None))
                .group_by(
                    WorkflowModel.organization_id,
                    WorkflowModel.workflow_permanent_id,
                )
                .subquery()
            )

            # Count workflows where the latest version is in this folder
            stmt = (
                select(func.count(WorkflowModel.workflow_permanent_id))
                .join(
                    subquery,
                    (WorkflowModel.organization_id == subquery.c.organization_id)
                    & (WorkflowModel.workflow_permanent_id == subquery.c.workflow_permanent_id)
                    & (WorkflowModel.version == subquery.c.max_version),
                )
                .where(WorkflowModel.folder_id == folder_id)
            )
            result = await session.execute(stmt)
            return result.scalar_one()

    @db_operation("get_folder_workflow_counts_batch")
    async def get_folder_workflow_counts_batch(
        self,
        folder_ids: list[str],
        organization_id: str,
    ) -> dict[str, int]:
        """Get workflow counts for multiple folders in a single query."""
        async with self.Session() as session:
            # Subquery to get the latest version for each workflow
            subquery = (
                select(
                    WorkflowModel.organization_id,
                    WorkflowModel.workflow_permanent_id,
                    func.max(WorkflowModel.version).label("max_version"),
                )
                .where(WorkflowModel.organization_id == organization_id)
                .where(WorkflowModel.deleted_at.is_(None))
                .group_by(
                    WorkflowModel.organization_id,
                    WorkflowModel.workflow_permanent_id,
                )
                .subquery()
            )

            # Count workflows grouped by folder_id
            stmt = (
                select(
                    WorkflowModel.folder_id,
                    func.count(WorkflowModel.workflow_permanent_id).label("count"),
                )
                .join(
                    subquery,
                    (WorkflowModel.organization_id == subquery.c.organization_id)
                    & (WorkflowModel.workflow_permanent_id == subquery.c.workflow_permanent_id)
                    & (WorkflowModel.version == subquery.c.max_version),
                )
                .where(WorkflowModel.folder_id.in_(folder_ids))
                .group_by(WorkflowModel.folder_id)
            )
            result = await session.execute(stmt)
            rows = result.all()

            # Convert to dict; folders with no workflows will be absent from the result
            return {row.folder_id: row.count for row in rows}

    @db_operation("update_workflow_folder")
    async def update_workflow_folder(
        self,
        workflow_permanent_id: str,
        organization_id: str,
        folder_id: str | None,
    ) -> Workflow | None:
        """Update folder assignment for the latest version of a workflow."""
        # Get the latest version of the workflow
        if self._workflow_reader is None:
            raise RuntimeError("workflow_reader dependency not set")
        latest_workflow = await self._workflow_reader.get_workflow_by_permanent_id(
            workflow_permanent_id=workflow_permanent_id,
            organization_id=organization_id,
        )

        if not latest_workflow:
            return None

        async with self.Session() as session:
            # Validate folder exists in-org if folder_id is provided
            if folder_id:
                stmt = (
                    select(FolderModel.folder_id)
                    .where(FolderModel.folder_id == folder_id)
                    .where(FolderModel.organization_id == organization_id)
                    .where(FolderModel.deleted_at.is_(None))
                    .with_for_update()
                )
                if (await session.scalar(stmt)) is None:
                    raise ValueError(f"Folder {folder_id} not found")

            workflow_model = await session.get(WorkflowModel, latest_workflow.workflow_id)
            if workflow_model:
                workflow_model.folder_id = folder_id
                workflow_model.modified_at = datetime.now(timezone.utc)

                # Update folder's modified_at in the same transaction
                if folder_id:
                    folder_model = await session.get(FolderModel, folder_id)
                    if folder_model:
                        folder_model.modified_at = datetime.now(timezone.utc)

                await session.commit()
                await session.refresh(workflow_model)

                return convert_to_workflow(workflow_model, self.debug_enabled)
            return None

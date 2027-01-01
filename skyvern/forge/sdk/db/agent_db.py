import asyncio
from typing import Any

import structlog
from sqlalchemy import (
    event,
    pool,
)
from sqlalchemy.engine import Engine
from sqlalchemy.engine.interfaces import ExceptionContext
from sqlalchemy.exc import (
    SQLAlchemyError,
)
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

try:
    from opentelemetry import trace
except ImportError:  # opentelemetry-api ships with the server extra only
    trace = None

from skyvern.config import settings
from skyvern.forge.sdk.db import postgres_engine_config
from skyvern.forge.sdk.db.base_alchemy_db import BaseAlchemyDB
from skyvern.forge.sdk.db.exceptions import ScheduleLimitExceededError, is_connection_failure  # noqa: F401
from skyvern.forge.sdk.db.repositories.agent_feedback import AgentFeedbackRepository
from skyvern.forge.sdk.db.repositories.artifacts import ArtifactsRepository
from skyvern.forge.sdk.db.repositories.browser_embeds import BrowserEmbedsRepository
from skyvern.forge.sdk.db.repositories.browser_recordings import BrowserRecordingsRepository
from skyvern.forge.sdk.db.repositories.browser_sessions import BrowserSessionsRepository
from skyvern.forge.sdk.db.repositories.credential_folders import CredentialFoldersRepository
from skyvern.forge.sdk.db.repositories.credentials import CredentialRepository
from skyvern.forge.sdk.db.repositories.debug import DebugRepository
from skyvern.forge.sdk.db.repositories.email_forwarding import EmailForwardingRepository
from skyvern.forge.sdk.db.repositories.employees import EmployeesRepository
from skyvern.forge.sdk.db.repositories.folders import FoldersRepository
from skyvern.forge.sdk.db.repositories.google_oauth import GoogleOAuthRepository
from skyvern.forge.sdk.db.repositories.microsoft_oauth import MicrosoftOAuthRepository
from skyvern.forge.sdk.db.repositories.observer import ObserverRepository
from skyvern.forge.sdk.db.repositories.organizations import OrganizationsRepository
from skyvern.forge.sdk.db.repositories.otp import OTPRepository
from skyvern.forge.sdk.db.repositories.run_execution_leases import RunExecutionLeasesRepository
from skyvern.forge.sdk.db.repositories.run_feedback import RunFeedbackRepository
from skyvern.forge.sdk.db.repositories.schedules import SchedulesRepository
from skyvern.forge.sdk.db.repositories.scripts import ScriptsRepository
from skyvern.forge.sdk.db.repositories.self_heal import SelfHealRepository
from skyvern.forge.sdk.db.repositories.sms import SMSRepository
from skyvern.forge.sdk.db.repositories.tags import TagsRepository
from skyvern.forge.sdk.db.repositories.tasks import TasksRepository
from skyvern.forge.sdk.db.repositories.uploaded_files import UploadedFilesRepository
from skyvern.forge.sdk.db.repositories.workflow_parameters import WorkflowParametersRepository
from skyvern.forge.sdk.db.repositories.workflow_run_attempts import WorkflowRunAttemptsRepository
from skyvern.forge.sdk.db.repositories.workflow_run_credential_selections import (
    WorkflowRunCredentialSelectionsRepository,
)
from skyvern.forge.sdk.db.repositories.workflow_run_groups import WorkflowRunGroupsRepository
from skyvern.forge.sdk.db.repositories.workflow_runs import WorkflowRunsRepository
from skyvern.forge.sdk.db.repositories.workflows import WorkflowsRepository
from skyvern.forge.sdk.db.utils import (
    _custom_json_serializer,
)

LOG = structlog.get_logger()

TRANSACTION_POOLER_PORT = postgres_engine_config.TRANSACTION_POOLER_PORT
_ENFORCING_SSL_MODES = postgres_engine_config._ENFORCING_SSL_MODES
_asyncpg_prepared_statement_name = postgres_engine_config._asyncpg_prepared_statement_name
_is_transaction_pooler = postgres_engine_config._is_transaction_pooler
_normalize_asyncpg_ssl_query = postgres_engine_config._normalize_asyncpg_ssl_query
DB_CONNECTION_ERROR_FINGERPRINT = "db-connection-unavailable"


def _postgres_connect_args(database_string: str) -> dict[str, Any]:
    return postgres_engine_config._postgres_connect_args(database_string, logger=LOG)


def _build_engine(database_string: str) -> AsyncEngine:
    """
    Build a SQLAlchemy async engine.

    Supports both PostgreSQL and SQLite (via aiosqlite) dialects.

    PostgreSQL behaviour:
      Connect args are chosen by the connection target (see _postgres_connect_args):
      transaction poolers get SSL + no prepared statements + no startup options,
      direct connections get a session statement_timeout. DISABLE_CONNECTION_POOL
      independently selects NullPool (True) vs QueuePool (False).

    SQLite behaviour:
      For :memory: databases, uses StaticPool to keep the single connection alive.
      For file-backed databases, enables WAL mode for concurrent read support.
      Always enables foreign key enforcement via PRAGMA.
    """
    if database_string.startswith("sqlite"):
        from skyvern.config import _ensure_sqlite_dir

        _ensure_sqlite_dir(database_string)
        is_memory = ":memory:" in database_string
        engine_kwargs: dict[str, Any] = {
            "json_serializer": _custom_json_serializer,
        }
        if is_memory:
            engine_kwargs["poolclass"] = pool.StaticPool
            engine_kwargs["connect_args"] = {"check_same_thread": False}
        engine = create_async_engine(database_string, **engine_kwargs)

        @event.listens_for(engine.sync_engine, "connect")
        def _set_sqlite_pragmas(dbapi_conn: Any, connection_record: Any) -> None:
            cursor = dbapi_conn.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            if not is_memory:
                cursor.execute("PRAGMA journal_mode=WAL")
            cursor.close()

        return engine

    database_string, connect_args = postgres_engine_config.postgres_engine_config_kwargs(database_string, logger=LOG)
    if settings.DISABLE_CONNECTION_POOL:
        return create_async_engine(
            database_string,
            json_serializer=_custom_json_serializer,
            connect_args=connect_args,
            poolclass=pool.NullPool,
        )

    return create_async_engine(
        database_string,
        json_serializer=_custom_json_serializer,
        connect_args=connect_args,
        pool_pre_ping=True,
        pool_size=settings.DATABASE_POOL_SIZE,
        max_overflow=settings.DATABASE_POOL_MAX_OVERFLOW,
        pool_timeout=settings.DATABASE_POOL_TIMEOUT,
        pool_recycle=settings.DATABASE_POOL_RECYCLE,
    )


def _fingerprint_connection_error(context: ExceptionContext) -> None:
    # A refused connect or a dropped session carries a psycopg message that lists the pooler hosts in
    # varying order, so error tracking would open one issue per ordering; pin those to one fingerprint.
    if trace is None or not is_connection_failure(context.original_exception):
        return
    trace.get_current_span().set_attribute("error.fingerprint", DB_CONNECTION_ERROR_FINGERPRINT)


event.listen(Engine, "handle_error", _fingerprint_connection_error)


__all__ = ["AgentDB", "ScheduleLimitExceededError"]


class AgentDB(BaseAlchemyDB):
    def __init__(self, database_string: str, debug_enabled: bool = False, db_engine: AsyncEngine | None = None) -> None:
        super().__init__(db_engine or _build_engine(database_string))
        self.debug_enabled = debug_enabled
        # Global lock for SQLite schedule serialization. Unlike Postgres advisory locks
        # (which are scoped per org:workflow via hashtext(key)), this serializes ALL
        # schedule creates across all workflows. Acceptable for single-user embedded mode.
        self._sqlite_schedule_lock: asyncio.Lock | None = (
            asyncio.Lock() if self.engine.dialect.name == "sqlite" else None
        )
        # ponytail: Embedded SQLite is single-user; use keyed locks if concurrent local creates become material.
        self._sqlite_workflow_creation_lock: asyncio.Lock | None = (
            asyncio.Lock() if self.engine.dialect.name == "sqlite" else None
        )

        # -- Zero-dependency repositories --
        self.run_execution_leases = RunExecutionLeasesRepository(self.Session, debug_enabled, self.is_retryable_error)
        self.tasks = TasksRepository(self.Session, debug_enabled, self.is_retryable_error)
        self.workflows = WorkflowsRepository(
            self.Session,
            debug_enabled,
            self.is_retryable_error,
            db_engine=self.engine,
            sqlite_workflow_creation_lock=self._sqlite_workflow_creation_lock,
        )
        self.workflow_params = WorkflowParametersRepository(
            self.Session, debug_enabled, self.is_retryable_error, db_engine=self.engine
        )
        self.workflow_run_attempts = WorkflowRunAttemptsRepository(self.Session, debug_enabled, self.is_retryable_error)
        self.workflow_run_credential_selections = WorkflowRunCredentialSelectionsRepository(
            self.Session, debug_enabled, self.is_retryable_error
        )
        self.workflow_run_groups = WorkflowRunGroupsRepository(self.Session, debug_enabled, self.is_retryable_error)
        self.credentials = CredentialRepository(self.Session, debug_enabled, self.is_retryable_error)
        self.credential_folders = CredentialFoldersRepository(self.Session, debug_enabled, self.is_retryable_error)
        self.email_forwarding = EmailForwardingRepository(self.Session, debug_enabled, self.is_retryable_error)
        self.otp = OTPRepository(self.Session, debug_enabled, self.is_retryable_error)
        self.sms = SMSRepository(self.Session, debug_enabled, self.is_retryable_error)
        self.debug = DebugRepository(self.Session, debug_enabled, self.is_retryable_error)
        self.organizations = OrganizationsRepository(self.Session, debug_enabled, self.is_retryable_error)
        self.scripts = ScriptsRepository(self.Session, debug_enabled, self.is_retryable_error)
        self.self_heal = SelfHealRepository(self.Session, debug_enabled, self.is_retryable_error)
        self.tags = TagsRepository(self.Session, debug_enabled, self.is_retryable_error)
        self.browser_embeds = BrowserEmbedsRepository(self.Session, debug_enabled, self.is_retryable_error)
        self.browser_sessions = BrowserSessionsRepository(self.Session, debug_enabled, self.is_retryable_error)
        self.browser_recordings = BrowserRecordingsRepository(self.Session, debug_enabled, self.is_retryable_error)
        self.uploaded_files = UploadedFilesRepository(self.Session, debug_enabled, self.is_retryable_error)
        self.run_feedback = RunFeedbackRepository(self.Session, debug_enabled, self.is_retryable_error)
        self.agent_feedback = AgentFeedbackRepository(self.Session, debug_enabled, self.is_retryable_error)
        self.employees = EmployeesRepository(self.Session, debug_enabled, self.is_retryable_error)
        self.google_oauth = GoogleOAuthRepository(self.Session, debug_enabled, self.is_retryable_error)
        self.microsoft_oauth = MicrosoftOAuthRepository(self.Session, debug_enabled, self.is_retryable_error)
        self.schedules = SchedulesRepository(
            self.Session,
            debug_enabled,
            self.is_retryable_error,
            sqlite_schedule_lock=self._sqlite_schedule_lock,
        )

        # -- Cross-dependency repositories --
        self.workflow_runs = WorkflowRunsRepository(
            self.Session,
            debug_enabled,
            self.is_retryable_error,
            workflow_parameter_reader=self.workflow_params,
            dialect_name=self.engine.dialect.name,
        )
        self.artifacts = ArtifactsRepository(
            self.Session,
            debug_enabled,
            self.is_retryable_error,
            run_reader=self.workflow_runs,
        )
        self.folders = FoldersRepository(
            self.Session,
            debug_enabled,
            self.is_retryable_error,
            workflow_reader=self.workflows,
        )
        self.observer = ObserverRepository(
            self.Session,
            debug_enabled,
            self.is_retryable_error,
            task_reader=self.tasks,
        )

    def is_retryable_error(self, error: SQLAlchemyError) -> bool:
        error_msg = str(error).lower()
        return "server closed the connection" in error_msg

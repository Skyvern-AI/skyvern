from __future__ import annotations

import json
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Sequence
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal, NamedTuple
from typing import cast as typing_cast

import structlog
from pydantic import ValidationError
from sqlalchemy import (
    ColumnElement,
    Integer,
    Label,
    Select,
    Text,
    and_,
    bindparam,
    case,
    cast,
    delete,
    exists,
    false,
    func,
    insert,
    literal,
    literal_column,
    null,
    or_,
    select,
    true,
    union_all,
    update,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import RowMapping
from sqlalchemy.exc import IntegrityError, SQLAlchemyError, StatementError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import aliased, load_only, undefer
from sqlalchemy.sql.compiler import SQLCompiler
from sqlalchemy.sql.functions import FunctionElement
from sqlalchemy.sql.selectable import CompoundSelect, Join
from sqlalchemy.types import Boolean

from skyvern.constants import EMBER_RUN_CREATOR
from skyvern.exceptions import (
    InvalidWorkflowParameter,
    WorkflowAttemptDispatchSuperseded,
    WorkflowParameterNotFound,
    WorkflowRunNotFound,
)
from skyvern.forge import app
from skyvern.forge.failure_classifier import (
    DIAGNOSABLE_FAILURE_STATUSES,
    HAR_ANTI_BOT_DIAGNOSTIC_REASON_CODE,
    V3_MODEL_VERDICT_REASON_CODE,
    derive_failure_attribution,
    final_har_user_mapping_digest,
    final_har_user_match_claimed,
    final_har_user_match_spent,
    has_classifier_primary,
    with_diagnostic_entry,
    with_final_har_user_match_claim,
    with_final_har_user_match_result,
)
from skyvern.forge.sdk.artifact.models import Artifact, ArtifactType
from skyvern.forge.sdk.db._error_handling import db_operation
from skyvern.forge.sdk.db.base_alchemy_db import read_retry
from skyvern.forge.sdk.db.base_repository import BaseRepository
from skyvern.forge.sdk.db.datetime_utils import naive_utc_now, to_naive_utc
from skyvern.forge.sdk.db.enums import DispatchFinalizationStatus, WorkflowRunTriggerType
from skyvern.forge.sdk.db.exceptions import NotFoundError, OTPRequestAlreadyBoundError, RunsListSearchCanceled
from skyvern.forge.sdk.db.id import (
    BROWSER_PROFILE_PREFIX,
    CREDENTIAL_PREFIX,
    PERSISTENT_BROWSER_SESSION_ID,
    TASK_PREFIX,
    WORKFLOW_RUN_PREFIX,
)
from skyvern.forge.sdk.db.list_totals import (
    LIST_TOTAL_CAP,
    ListTotal,
    count_up_to,
    reapply_list_total_budget,
    start_list_total_budget,
)
from skyvern.forge.sdk.db.statement_timeout import (
    apply_statement_timeout,
    is_statement_timeout,
    reapply_statement_budget,
    start_statement_budget,
)
from skyvern.forge.sdk.db.tag_filters import run_tag_run_id_subqueries

if TYPE_CHECKING:
    from skyvern.forge.sdk.db.base_alchemy_db import _SessionFactory

from skyvern.forge.sdk.db._sentinels import _UNSET
from skyvern.forge.sdk.db.models import (
    ArtifactModel,
    CredentialParameterModel,
    OTPRequestBindingModel,
    PersistentBrowserSessionModel,
    StepModel,
    TaskModel,
    TaskRunModel,
    TaskV2Model,
    WorkflowModel,
    WorkflowParameterModel,
    WorkflowRunAttemptModel,
    WorkflowRunBlockModel,
    WorkflowRunCredentialSelectionModel,
    WorkflowRunGroupItemModel,
    WorkflowRunGroupModel,
    WorkflowRunLoginCredentialModel,
    WorkflowRunModel,
    WorkflowRunOutputParameterModel,
    WorkflowRunParameterModel,
)
from skyvern.forge.sdk.db.protocols import WorkflowParameterReader
from skyvern.forge.sdk.db.repositories.workflow_run_attempts import attempt_metadata_options, merge_attempt_progress
from skyvern.forge.sdk.db.utils import (
    browser_settings_receipt_replaceable,
    capped_jsonb_write,
    convert_to_artifact,
    convert_to_task,
    convert_to_workflow_run,
    convert_to_workflow_run_output_parameter,
    convert_to_workflow_run_parameter,
    load_workflow_definition,
    prefer_capped_columns,
    serialize_proxy_location,
)
from skyvern.forge.sdk.log_artifacts import save_workflow_run_logs, workflow_log_attempt
from skyvern.forge.sdk.schemas.persistent_browser_sessions import FORCED_WORKFLOW_SESSION_RUNNABLE_TYPE, is_final_status
from skyvern.forge.sdk.schemas.tasks import Task
from skyvern.forge.sdk.schemas.totp_codes import VerificationCodeRequest
from skyvern.forge.sdk.services.audit_events import record_run_cancel_audit
from skyvern.forge.sdk.services.request_principal import (
    UNATTRIBUTED_TASK_ACTOR,
    AuthKind,
    RequestPrincipal,
    api_key_actor_id,
    get_request_principal,
    key_requester_id,
    synthetic_user_id,
)
from skyvern.forge.sdk.workflow.constants import INTERIM_OUTPUT_SNAPSHOT_MAX_BYTES
from skyvern.forge.sdk.workflow.credential_selection import clear_credential_selections_for_retry
from skyvern.forge.sdk.workflow.models.parameter import WorkflowParameter, WorkflowParameterSensitivity
from skyvern.forge.sdk.workflow.models.workflow import (
    MIXED_RUN_DEFINITION_DIGEST,
    Workflow,
    WorkflowRun,
    WorkflowRunOutputParameter,
    WorkflowRunParameter,
    WorkflowRunStatus,
    resolve_reuse_browser_session,
)
from skyvern.forge.sdk.workflow.sequential_key import is_reuse_admission_off
from skyvern.forge.sdk.workflow.status_mapping import (
    BLOCK_STATUS_MAP,
    NONFINAL_BLOCK_STATUSES,
    STEP_STATUS_MAP,
    TASK_STATUS_MAP,
)
from skyvern.schemas.browser_settings import BrowserSettings, BrowserSettingsReceipt, requested_timezone_id
from skyvern.schemas.run_enums import WebhookDeliveryStatus, resolve_webhook_delivery_projection
from skyvern.schemas.runs import MAX_SEARCH_FETCH_LIMIT, TERMINAL_STATUSES, ProxyLocationInput, RunType
from skyvern.schemas.workflows import BlockStatus, BlockType
from skyvern.utils.run_data_scrub import scrub_failure_category, scrub_run_text

LOG = structlog.get_logger()
_OTP_REQUEST_BINDING_PK = "otp_request_bindings_pkey"


def strict_otp_unstarted_reservation_clause() -> ColumnElement[bool]:
    """The durable running-state fence used before a marked workflow run actually starts."""
    return and_(
        WorkflowRunModel.status == WorkflowRunStatus.running.value,
        WorkflowRunModel.otp_request_id.is_not(None),
        WorkflowRunModel.started_at.is_(None),
    )


def workflow_run_status_for_reads_expr() -> ColumnElement[str]:
    """SQL projection matching ``WorkflowRun.status_for_reads``."""
    return case(
        (strict_otp_unstarted_reservation_clause(), WorkflowRunStatus.queued.value),
        else_=WorkflowRunModel.status,
    )


def workflow_run_status_for_reads_filter(
    statuses: Collection[str | WorkflowRunStatus],
) -> ColumnElement[bool]:
    """Index-friendly raw predicates for filtering by the projected workflow-run status."""
    values = {status.value if isinstance(status, WorkflowRunStatus) else status for status in statuses}
    reservation = strict_otp_unstarted_reservation_clause()
    clauses: list[ColumnElement[bool]] = []
    if WorkflowRunStatus.queued.value in values:
        clauses.append(
            or_(
                WorkflowRunModel.status == WorkflowRunStatus.queued.value,
                reservation,
            )
        )
        values.remove(WorkflowRunStatus.queued.value)
    if WorkflowRunStatus.running.value in values:
        clauses.append(
            and_(
                WorkflowRunModel.status == WorkflowRunStatus.running.value,
                ~reservation,
            )
        )
        values.remove(WorkflowRunStatus.running.value)
    if values:
        clauses.append(WorkflowRunModel.status.in_(values))
    return or_(*clauses) if clauses else false()


def _is_duplicate_otp_request_binding(error: IntegrityError) -> bool:
    constraint_name = getattr(getattr(error.orig, "diag", None), "constraint_name", None)
    if constraint_name == _OTP_REQUEST_BINDING_PK:
        return True
    error_text = str(error.orig).lower()
    return (
        _OTP_REQUEST_BINDING_PK in error_text
        or "unique constraint failed: otp_request_bindings.organization_id, otp_request_bindings.otp_request_id"
        in error_text
    )


def _bound_otp_request_error(binding: OTPRequestBindingModel) -> OTPRequestAlreadyBoundError:
    owner_id = binding.owner_task_id if binding.owner_type == "task" else binding.owner_workflow_run_id
    if owner_id is None:
        raise RuntimeError("OTP request binding has no owner")
    return OTPRequestAlreadyBoundError(owner_type=binding.owner_type, owner_id=owner_id)


# Well under the connection's own DATABASE_STATEMENT_TIMEOUT_MS, so an unanswerable free-text search
# hands the connection back rather than holding it until that expires. Budget for the whole read, not
# per statement: the search path runs a second fallback query, and PostgreSQL gives each its own timeout.
RUNS_LIST_STATEMENT_TIMEOUT_SECONDS = 30


@dataclass(frozen=True)
class RunInputSearchAccess:
    run_inputs: bool = False
    agent_definition: bool = False


# A search over run inputs lets a caller rebuild what it matches a few characters at a time, so each arm is off unless
# the list route grants it: parameter values, headers, webhook URL and credential picks need run read; parameter names
# and the agent's credential binding need agent read.
RUN_INPUT_SEARCH_ACCESS: ContextVar[RunInputSearchAccess] = ContextVar(
    "run_input_search_access", default=RunInputSearchAccess()
)


def _runs_list_search_id_prefix(search_key: str) -> str | None:
    prefix, _, int_id = search_key.partition("_")
    return prefix if int_id.isdigit() else None


# Every digit-form run and task id generated since March 2023 carries at least this many digits, so a shorter
# one is a partial id still being typed and keeps the substring match. Ids reach 19 digits in November 2029,
# after which an 18-digit prefix would read as complete unless this floor rises.
_COMPLETE_RUN_ID_MIN_DIGITS = 18


def _complete_run_id_prefix(search_key: str) -> str | None:
    prefix, _, int_id = search_key.partition("_")
    if prefix not in (WORKFLOW_RUN_PREFIX, TASK_PREFIX) or not (int_id.isascii() and int_id.isdigit()):
        return None
    return prefix if len(int_id) >= _COMPLETE_RUN_ID_MIN_DIGITS else None


def is_indexed_runs_list_search_key(search_key: str) -> bool:
    return (
        _runs_list_search_id_prefix(search_key) in (BROWSER_PROFILE_PREFIX, PERSISTENT_BROWSER_SESSION_ID)
        or _complete_run_id_prefix(search_key) is not None
    )


def _is_bounded_runs_list_read(session: AsyncSession, search_key: str | None, *, heap_filters: bool = False) -> bool:
    """Whether a runs-list read runs under ``RUNS_LIST_STATEMENT_TIMEOUT_SECONDS``.

    Unindexed free-text search and the unindexed ``heap_filters`` can read a whole run history, so they are capped.
    """
    if not heap_filters and (not search_key or is_indexed_runs_list_search_key(search_key)):
        return False
    return session.bind.dialect.name == "postgresql"


def _merges_orphan_workflow_runs(search_key: str | None, workflow_permanent_ids: list[str] | None) -> bool:
    return bool(search_key) or bool(workflow_permanent_ids)


_PRIMARY_FAILURE_CATEGORY_STATUSES = (
    WorkflowRunStatus.failed.value,
    WorkflowRunStatus.terminated.value,
    WorkflowRunStatus.timed_out.value,
)
_NON_PRIMARY_FAILURE_REASON_CODES = (
    HAR_ANTI_BOT_DIAGNOSTIC_REASON_CODE,
    V3_MODEL_VERDICT_REASON_CODE,
)


def _list_total_cap(search_key: str | None) -> int:
    # An unindexed free-text count is expensive, so it stops sooner; the total still counts matches, not reachable rows.
    if search_key and not is_indexed_runs_list_search_key(search_key):
        return MAX_SEARCH_FETCH_LIMIT
    return LIST_TOTAL_CAP


class WorkflowRunBlockErrorRow(NamedTuple):
    workflow_run_block_id: str
    error_codes: list[str]
    failure_reason: str | None
    output: Any
    block_type: str
    label: str | None = None
    current_index: int | None = None
    final_url: str | None = None


@dataclass(frozen=True)
class WorkflowRunDispatchFinalization:
    disposition: Literal["accepted", "already_terminal", "denied"]
    workflow_run: WorkflowRun | None
    attempt_number: int
    dispatch_claim_started_at: datetime | None
    pre_execution: bool
    transitioned: bool = False
    repaired: bool = False


async def _pin_first_attempt_browser_session(
    session: AsyncSession,
    *,
    workflow_run_id: str,
    organization_id: str,
    browser_session_id: str,
    attempt_number: int,
) -> bool:
    attempt = await session.scalar(
        select(WorkflowRunAttemptModel)
        .filter_by(
            workflow_run_id=workflow_run_id,
            organization_id=organization_id,
            attempt_number=1,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    browser = await session.scalar(
        select(PersistentBrowserSessionModel)
        .filter_by(
            persistent_browser_session_id=browser_session_id,
            organization_id=organization_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if (
        attempt_number != 1
        or attempt is None
        or browser is None
        or browser.deleted_at is not None
        or browser.completed_at is not None
        or browser.close_requested_at is not None
        or is_final_status(browser.status)
        or attempt.pinned_browser_session_id not in (None, browser_session_id)
    ):
        return False
    attempt.pinned_browser_session_id = browser_session_id
    return True


async def lock_workflow_run_for_dispatch(
    session: AsyncSession,
    *,
    workflow_run_id: str,
    organization_id: str,
    attempt_number: int,
    dispatch_claim_started_at: datetime | None,
    allow_terminal: bool = False,
    nowait: bool = False,
    nonterminal_only: bool = False,
) -> WorkflowRunModel | None:
    query = select(WorkflowRunModel).filter_by(workflow_run_id=workflow_run_id, organization_id=organization_id)
    if nonterminal_only:
        query = query.where(
            WorkflowRunModel.status.in_([status.value for status in WorkflowRunStatus if not status.is_final()])
        )
    run = await session.scalar(
        query.with_for_update(nowait=nowait).execution_options(populate_existing=True, autoflush=False)
    )
    if run is None:
        return None
    attempt = await session.scalar(
        select(WorkflowRunAttemptModel)
        .filter_by(workflow_run_id=workflow_run_id)
        .order_by(WorkflowRunAttemptModel.attempt_number.desc())
        .limit(1)
        .with_for_update(nowait=nowait)
        .execution_options(populate_existing=True, autoflush=False)
    )
    if (
        attempt_number < 1
        or (attempt is None and (attempt_number != 1 or dispatch_claim_started_at is not None))
        or (
            attempt is not None
            and (
                attempt.attempt_number != attempt_number
                or attempt.organization_id != organization_id
                or (
                    dispatch_claim_started_at is not None
                    and to_naive_utc(attempt.started_at) != to_naive_utc(dispatch_claim_started_at)
                )
            )
        )
    ):
        raise WorkflowAttemptDispatchSuperseded(workflow_run_id, attempt_number)
    if not allow_terminal and (
        WorkflowRunStatus(run.status).is_final()
        or (
            attempt is not None
            and (
                attempt.retry_decision is not None
                or attempt.finished_at is not None
                or WorkflowRunStatus(attempt.status).is_final()
            )
        )
    ):
        return None
    return run


class _AncestryJoin(Join):
    inherit_cache = True


@compiles(_AncestryJoin, "sqlite")
def _compile_ancestry_join(element: _AncestryJoin, compiler: SQLCompiler, **kwargs: Any) -> str:
    # SQLite only preserves loop order for CROSS JOIN, including when parent-id statistics are sparse.
    return compiler.visit_join(element, **kwargs).replace(" JOIN ", " CROSS JOIN ", 1)


class _HeaderSearchMatch(FunctionElement[bool]):
    """A header name, or a value that is one bare parameter reference, matches the LIKE pattern."""

    type = Boolean()
    inherit_cache = True


@compiles(_HeaderSearchMatch)
def _compile_header_search_match(element: _HeaderSearchMatch, compiler: SQLCompiler, **kwargs: Any) -> str:
    headers, pattern = (compiler.process(clause, **kwargs) for clause in element.clauses)
    # Rows may hold a JSON null rather than SQL NULL, which json_each_text rejects. The regex mirrors
    # _FULL_TEMPLATE_REFERENCE_RE in skyvern/utils/templating.py.
    return (
        f"EXISTS (SELECT 1 FROM json_each_text(CASE WHEN json_typeof({headers}) = 'object' THEN {headers} "
        f"ELSE '{{}}'::json END) AS header WHERE header.key ILIKE {pattern} ESCAPE '/' OR "
        f"(header.value ~ '^\\s*\\{{\\{{\\s*[A-Za-z_][A-Za-z0-9_]*\\s*\\}}\\}}\\s*$' "
        f"AND header.value ILIKE {pattern} ESCAPE '/'))"
    )


@compiles(_HeaderSearchMatch, "sqlite")
def _compile_header_search_match_sqlite(element: _HeaderSearchMatch, compiler: SQLCompiler, **kwargs: Any) -> str:
    # SQLite has no regex operator, so only header names match.
    headers, pattern = (compiler.process(clause, **kwargs) for clause in element.clauses)
    return (
        f"EXISTS (SELECT 1 FROM json_each(CASE WHEN json_type({headers}) = 'object' THEN {headers} ELSE '{{}}' END) "
        f"AS header WHERE header.key LIKE {pattern} ESCAPE '/')"
    )


def _contains_pattern(search_key: str) -> str:
    escaped = search_key.replace("/", "//").replace("%", "/%").replace("_", "/_")
    return f"%{escaped}%"


def _bounded_interim_outputs(outputs: Sequence[WorkflowRunOutputParameterModel]) -> dict[str, Any]:
    entries = [
        {
            "output_parameter_id": output.output_parameter_id,
            "value": output.value,
            "created_at": output.created_at.isoformat(),
        }
        for output in outputs
    ]
    marker = {"truncated": True, "reason": "interim_output_snapshot_budget_exceeded"}
    value_sizes = [len(json.dumps(entry["value"]).encode("utf-8")) for entry in entries]
    envelope_size = len(json.dumps({"output_parameters": [], "omitted_output_count": len(entries)}).encode("utf-8")) - 2
    size = (
        envelope_size
        + 2
        + max(0, len(entries) - 1) * 2
        + sum(
            len(json.dumps({**entry, "value": None}).encode("utf-8")) - 4 + value_size
            for entry, value_size in zip(entries, value_sizes)
        )
    )
    marker_size = len(json.dumps(marker).encode("utf-8"))
    for index in sorted(range(len(entries)), key=value_sizes.__getitem__, reverse=True):
        if size <= INTERIM_OUTPUT_SNAPSHOT_MAX_BYTES:
            break
        if value_sizes[index] > marker_size:
            entries[index]["value"] = marker.copy()
            size -= value_sizes[index] - marker_size
    retained: list[dict[str, Any]] = []
    retained_size = envelope_size + 2
    for entry in entries:
        entry_size = len(json.dumps(entry).encode("utf-8")) + (2 if retained else 0)
        if retained_size + entry_size > INTERIM_OUTPUT_SNAPSHOT_MAX_BYTES:
            break
        retained.append(entry)
        retained_size += entry_size
    return {"output_parameters": retained, "omitted_output_count": len(entries) - len(retained)}


def _noncredential_lane_variants(base: Select) -> tuple[Select, Select]:
    """Split the widened non-session lane into two index-eligible candidates whose union equals
    ``browser_session_id IS NULL OR sequential_credential_id IS NOT NULL``.

    A single OR of those two predicates cannot use ``ix_workflow_runs_sequential_key_lookup`` (partial
    on ``browser_session_id IS NULL``), so it de-indexes the pre-existing sequential-key/whole-workflow
    lookups on the high-write ``workflow_runs`` table. Kept apart, the legacy lane stays on that partial
    index and the rare credential-composed lane rides the ``workflow_permanent_id`` index. Callers run
    both and pick the winner by the caller's own ordering — identical result set, index-eligible shape.
    """
    return (
        base.filter(WorkflowRunModel.browser_session_id.is_(None)),
        base.filter(WorkflowRunModel.sequential_credential_id.isnot(None)),
    )


def _merge_script_run(
    existing: dict | None,
    ai_fallback_triggered: bool | None,
    script_id: str | None,
    script_revision_id: str | None,
) -> dict:
    """Merge-on-write semantics for `workflow_runs.script_run`.

    Callers update different facets of `script_run` at different points in a
    run's lifecycle — setup time writes script identity, mid-execution fallback
    writes `ai_fallback_triggered=True`. A replace-based update would clobber
    whichever facet the caller didn't touch, so merge preserves the other.

    Pure function for testability (see `tests/unit/db/
    test_workflow_runs_script_run_merge.py`). None-valued params are skipped;
    non-None params overwrite the corresponding key in the merged dict.
    """
    merged = dict(existing or {})
    if ai_fallback_triggered is not None:
        merged["ai_fallback_triggered"] = ai_fallback_triggered
    if script_id is not None:
        merged["script_id"] = script_id
    if script_revision_id is not None:
        merged["script_revision_id"] = script_revision_id
    return merged


async def _allocate_serialized_queue_ticket(
    session: Any,
    *,
    organization_id: str,
    workflow_run_id: str,
) -> datetime:
    """Allocate the monotonic queue ticket used by serialized workflow publication."""
    latest_ticket = await session.scalar(
        select(func.max(WorkflowRunModel.queued_at))
        .where(WorkflowRunModel.organization_id == organization_id)
        .where(WorkflowRunModel.workflow_run_id != workflow_run_id)
        .where(
            WorkflowRunModel.status.in_(
                [
                    WorkflowRunStatus.queued,
                    WorkflowRunStatus.running,
                    WorkflowRunStatus.paused,
                ]
            )
        )
    )
    database_now = await session.scalar(select(func.now()))
    if database_now is None:
        raise RuntimeError("Database did not return a serialized queue timestamp")
    database_now = to_naive_utc(database_now)
    assert database_now is not None
    if latest_ticket is None:
        return database_now
    latest_ticket_utc = to_naive_utc(latest_ticket)
    assert latest_ticket_utc is not None
    return max(database_now, latest_ticket_utc + timedelta(microseconds=1))


@dataclass(frozen=True)
class PrepareNextAttemptResult:
    """The durable outcome of one caller trying to reopen a retry attempt."""

    status: Literal["inserted", "already_prepared", "failed"]
    pinned_browser_session_id: str | None = None
    serialized_identity: bool = False


async def _has_serialized_publication_identity(
    session: Any,
    workflow_run: WorkflowRunModel,
    *,
    browser_session_id: str | None,
    browser_address: str | None,
    sequential_credential_id: str | None = None,
    use_existing_browser_session: bool = True,
) -> bool:
    """Return the publication-lane predicate shared by publication and retry preparation."""
    effective_browser_session_id = (
        workflow_run.browser_session_id
        if use_existing_browser_session and browser_session_id is None
        else browser_session_id
    )
    credential_id = sequential_credential_id or workflow_run.sequential_credential_id
    active_reuse_bound_key = (
        workflow_run.reuse_bound_key if not is_reuse_admission_off(workflow_run.reuse_bound_key) else None
    )
    serialized_publication = bool(
        credential_id
        or (effective_browser_session_id and not workflow_run.debug_session_id)
        or browser_address
        or workflow_run.sequential_key
        or active_reuse_bound_key
    )
    if not serialized_publication and workflow_run.workflow_id:
        workflow = await session.get(
            WorkflowModel,
            workflow_run.workflow_id,
            options=[load_only(WorkflowModel.run_sequentially, WorkflowModel.reuse_browser_session)],
        )
        serialized_publication = bool(
            workflow
            and (
                workflow.run_sequentially
                or (
                    not workflow_run.start_fresh_browser
                    and resolve_reuse_browser_session(
                        run_override=workflow_run.reuse_browser_session,
                        workflow_default=workflow.reuse_browser_session,
                    )
                )
            )
        )
    return serialized_publication


async def _first_queued_at(
    session: AsyncSession, workflow_run: WorkflowRunModel, *, sequential_credential_id: str | None = None
) -> datetime:
    """A serialized run takes the next org-wide queue ticket; the caller must hold its publication-lane locks."""
    if await _has_serialized_publication_identity(
        session,
        workflow_run,
        browser_session_id=workflow_run.browser_session_id,
        browser_address=workflow_run.browser_address,
        sequential_credential_id=sequential_credential_id,
    ):
        return await _allocate_serialized_queue_ticket(
            session, organization_id=workflow_run.organization_id, workflow_run_id=workflow_run.workflow_run_id
        )
    return naive_utc_now()


async def _hidden_workflow_ids(organization_id: str) -> frozenset[str] | None:
    """Workflows in folders the caller cannot see, resolved once per request; await it before opening a session."""
    return await app.AGENT_FUNCTION.hidden_workflow_permanent_ids(get_request_principal(), organization_id)


async def _folder_access_filter(
    organization_id: str, workflow_permanent_id: ColumnElement[str | None]
) -> ColumnElement[bool] | None:
    principal = get_request_principal()
    scoped_folder_ceiling = (
        principal is not None and principal.api_key_access_mode == "scoped" and principal.api_key_reach == "folders"
    )
    hidden = await app.AGENT_FUNCTION.hidden_workflow_permanent_ids(principal, organization_id)
    if scoped_folder_ceiling:
        return and_(workflow_permanent_id.is_not(None), workflow_permanent_id.not_in(hidden or frozenset()))
    if not hidden:
        return None
    # Runs with no workflow (standalone tasks) stay org-wide, as before folder ACLs.
    return or_(workflow_permanent_id.is_(None), workflow_permanent_id.not_in(hidden))


def _final_webhook_claim_is_free(stale_before: datetime) -> ColumnElement[bool]:
    # The claim is a finalized_at with no status yet: recording the outcome completes it, and a reset clears both.
    # An unrecorded claim older than stale_before outlived any bounded delivery, so its sender is gone.
    return and_(
        WorkflowRunModel.webhook_delivery_status.is_(None),
        or_(
            WorkflowRunModel.webhook_delivery_finalized_at.is_(None),
            WorkflowRunModel.webhook_delivery_finalized_at < stale_before,
        ),
    )


class FinalWebhookDeliveryState(NamedTuple):
    status: str | None
    finalized_at: datetime | None


class WorkflowRunsRepository(BaseRepository):
    """Database operations for workflow runs."""

    @db_operation("record_workflow_run_login_credentials", log_errors=False)
    async def record_login_credentials(
        self, *, organization_id: str, workflow_run_id: str, credential_ids: set[str]
    ) -> None:
        async with self.Session() as session:
            insert = sqlite_insert if session.get_bind().dialect.name == "sqlite" else pg_insert
            rows = [
                {"workflow_run_id": workflow_run_id, "organization_id": organization_id, "credential_id": credential_id}
                for credential_id in sorted(credential_ids)
            ]
            await session.execute(insert(WorkflowRunLoginCredentialModel).values(rows).on_conflict_do_nothing())
            await session.commit()

    @db_operation("list_workflow_run_activity_for_export", log_errors=False)
    async def list_for_activity_export(
        self,
        *,
        organization_id: str,
        since: datetime,
        until: datetime,
        before_created_at: datetime | None,
        before_workflow_run_id: str | None,
        limit: int,
    ) -> list[RowMapping]:
        filters = [
            WorkflowRunModel.organization_id == organization_id,
            WorkflowRunModel.created_at >= to_naive_utc(since),
            WorkflowRunModel.created_at <= to_naive_utc(until),
            WorkflowRunModel.parent_workflow_run_id.is_(None),
        ]
        before_created_at = to_naive_utc(before_created_at)
        if before_created_at is not None and before_workflow_run_id is not None:
            filters.append(
                (WorkflowRunModel.created_at < before_created_at)
                | (
                    (WorkflowRunModel.created_at == before_created_at)
                    & (WorkflowRunModel.workflow_run_id < before_workflow_run_id)
                )
            )
            # Bound the index walk at the cursor instead of filtering every newer run.
            filters.append(WorkflowRunModel.created_at <= before_created_at)

        async with self.Session() as session:
            return list(
                (
                    await session.execute(
                        select(
                            WorkflowRunModel.workflow_run_id,
                            WorkflowRunModel.created_at,
                            WorkflowRunModel.workflow_permanent_id,
                            WorkflowRunModel.trigger_type,
                            WorkflowRunModel.created_by,
                            WorkflowRunModel.requested_by,
                            WorkflowRunModel.workflow_schedule_id,
                            WorkflowRunModel.retried_from_workflow_run_id,
                        )
                        .where(*filters)
                        .order_by(WorkflowRunModel.created_at.desc(), WorkflowRunModel.workflow_run_id.desc())
                        .limit(limit)
                    )
                )
                .mappings()
                .all()
            )

    async def finalize_workflow_run_for_dispatch(
        self,
        *,
        workflow_run_id: str,
        organization_id: str,
        attempt_number: int,
        dispatch_claim_started_at: datetime | None,
        status: DispatchFinalizationStatus,
        failure_reason: str | None,
        failure_category: list[dict[str, Any]] | None = None,
        cascade_children: bool = True,
        pre_execution: bool = False,
        reserved_otp_request_id: str | None = None,
        reserved_job_id: str | None = None,
    ) -> WorkflowRunDispatchFinalization:
        denied = WorkflowRunDispatchFinalization(
            "denied", None, attempt_number, dispatch_claim_started_at, pre_execution
        )
        async with self.Session() as session:
            observed_status = await session.scalar(
                select(WorkflowRunModel.status).filter_by(
                    workflow_run_id=workflow_run_id, organization_id=organization_id
                )
            )
            if observed_status is None:
                return denied
            terminal_observed = WorkflowRunStatus(observed_status).is_final()
            try:
                run = await lock_workflow_run_for_dispatch(
                    session,
                    workflow_run_id=workflow_run_id,
                    organization_id=organization_id,
                    attempt_number=attempt_number,
                    dispatch_claim_started_at=dispatch_claim_started_at,
                    allow_terminal=True,
                    nowait=terminal_observed,
                    nonterminal_only=not terminal_observed,
                )
                if run is None and not terminal_observed:
                    # A terminal commit before the locking snapshot must not introduce a wait.
                    # Lock contention raises so the activity retries the complete repair.
                    run = await lock_workflow_run_for_dispatch(
                        session,
                        workflow_run_id=workflow_run_id,
                        organization_id=organization_id,
                        attempt_number=attempt_number,
                        dispatch_claim_started_at=dispatch_claim_started_at,
                        allow_terminal=True,
                        nowait=True,
                    )
            except WorkflowAttemptDispatchSuperseded:
                return denied
            if run is None:
                return denied
            # The run and latest attempt remain locked until the entire cascade commits.
            attempt = await session.scalar(
                select(WorkflowRunAttemptModel)
                .filter_by(workflow_run_id=workflow_run_id)
                .order_by(WorkflowRunAttemptModel.attempt_number.desc())
                .limit(1)
            )
            # A strict dispatch reserves its run as running; only that dispatch may fail it before it starts.
            pre_execution_status_allowed = run.status in (WorkflowRunStatus.created, WorkflowRunStatus.queued) or (
                reserved_otp_request_id is not None
                and reserved_job_id is not None
                and run.status == WorkflowRunStatus.running
                and run.otp_request_id == reserved_otp_request_id
                and run.job_id == reserved_job_id
            )
            if pre_execution and (
                not pre_execution_status_allowed
                or run.started_at is not None
                or (
                    attempt is not None
                    and (
                        attempt.status != "queued"
                        or attempt.started_at is not None
                        or attempt.retry_decision is not None
                        or attempt.finished_at is not None
                    )
                )
            ):
                return denied
            terminal = WorkflowRunStatus(run.status).is_final()
            if (
                not terminal
                and attempt is not None
                and (
                    attempt.retry_decision is not None
                    or attempt.finished_at is not None
                    or WorkflowRunStatus(attempt.status).is_final()
                )
            ):
                return denied
            repair_timeout = terminal and run.status == status == WorkflowRunStatus.timed_out
            changed = False
            now = naive_utc_now()
            if not terminal:
                run.status, run.finished_at = status.value, now
                if failure_reason is not None:
                    run.failure_reason = scrub_run_text(failure_reason, workflow_run_id)
                if failure_category is not None:
                    run.failure_category = scrub_failure_category(failure_category, workflow_run_id)
                # First writer wins, as in the other terminal writes; the locked row was just re-read.
                if run.failure_attribution is None:
                    run.failure_attribution = derive_failure_attribution(failure_category)
                changed = True
            elif repair_timeout and run.finished_at is None:
                run.finished_at = now
                changed = True
            if cascade_children and (not terminal or repair_timeout):
                reason = f"Workflow run {status.value}: child entity cascade cleanup."
                task_ids = select(TaskModel.task_id).where(
                    TaskModel.workflow_run_id == workflow_run_id,
                    func.coalesce(TaskModel.attempt_number, 1) == attempt_number,
                )
                for statement in (
                    update(WorkflowRunBlockModel)
                    .where(
                        # No index leads with workflow_run_id; without the org the update scans the whole table.
                        WorkflowRunBlockModel.organization_id == organization_id,
                        WorkflowRunBlockModel.workflow_run_id == workflow_run_id,
                        func.coalesce(WorkflowRunBlockModel.attempt_number, 1) == attempt_number,
                        WorkflowRunBlockModel.status.in_(NONFINAL_BLOCK_STATUSES),
                    )
                    .values(status=BLOCK_STATUS_MAP[status].value, failure_reason=reason),
                    update(TaskModel)
                    .where(
                        TaskModel.task_id.in_(task_ids),
                        TaskModel.status.in_(["created", "queued", "running"]),
                    )
                    .values(
                        status=TASK_STATUS_MAP[status].value,
                        failure_reason=reason,
                        finished_at=func.coalesce(TaskModel.finished_at, now),
                    ),
                    update(StepModel)
                    .where(
                        StepModel.task_id.in_(task_ids),
                        StepModel.status.in_(["created", "running"]),
                    )
                    .values(
                        status=STEP_STATUS_MAP[status].value, finished_at=func.coalesce(StepModel.finished_at, now)
                    ),
                ):
                    result = await session.execute(statement)
                    changed = bool(result.rowcount) or changed
            await session.flush()
            # Freeze before releasing the locks; a post-commit read may already be N+1.
            snapshot = convert_to_workflow_run(run)
            if changed:
                await session.commit()
            finalization = WorkflowRunDispatchFinalization(
                "already_terminal" if terminal else "accepted",
                snapshot,
                attempt_number,
                dispatch_claim_started_at,
                pre_execution,
                transitioned=not terminal,
                repaired=terminal and changed,
            )
        if finalization.transitioned:
            with workflow_log_attempt(workflow_run_id, attempt_number):
                await save_workflow_run_logs(workflow_run_id)
        return finalization

    def __init__(
        self,
        session_factory: _SessionFactory,
        debug_enabled: bool = False,
        is_retryable_error_fn: Callable[[SQLAlchemyError], bool] | None = None,
        workflow_parameter_reader: WorkflowParameterReader | None = None,
        dialect_name: str = "postgresql",
    ) -> None:
        super().__init__(session_factory, debug_enabled, is_retryable_error_fn)
        self._workflow_parameter_reader = workflow_parameter_reader
        self._dialect_name = dialect_name

    @staticmethod
    def _workflow_deleted_expr(
        workflow_permanent_id_col: ColumnElement[str | None],
        organization_id_col: ColumnElement[str],
    ) -> Label[bool]:
        active_workflow_exists = (
            select(1)
            .select_from(WorkflowModel)
            .where(
                and_(
                    WorkflowModel.workflow_permanent_id == workflow_permanent_id_col,
                    WorkflowModel.organization_id == organization_id_col,
                    WorkflowModel.deleted_at.is_(None),
                )
            )
            .correlate_except(WorkflowModel)
            .exists()
        )
        return and_(
            workflow_permanent_id_col.isnot(None),
            ~active_workflow_exists,
        ).label("workflow_deleted")

    async def link_browser_session_for_dispatch(
        self,
        *,
        workflow_run_id: str,
        organization_id: str,
        browser_session_id: str,
        attempt_number: int,
        dispatch_claim_started_at: datetime | None,
        expected_browser_session_id: str | None,
        pin_first_attempt: bool,
    ) -> bool:
        async with self.Session() as session:
            run = await lock_workflow_run_for_dispatch(
                session,
                workflow_run_id=workflow_run_id,
                organization_id=organization_id,
                attempt_number=attempt_number,
                dispatch_claim_started_at=dispatch_claim_started_at,
            )
            if run is None or run.browser_session_id not in (browser_session_id, expected_browser_session_id):
                return False
            run.browser_session_id = browser_session_id
            if pin_first_attempt and not await _pin_first_attempt_browser_session(
                session,
                workflow_run_id=workflow_run_id,
                organization_id=organization_id,
                browser_session_id=browser_session_id,
                attempt_number=attempt_number,
            ):
                return False
            await session.commit()
            return True

    async def pin_browser_session_for_dispatch(
        self,
        *,
        workflow_run_id: str,
        organization_id: str,
        browser_session_id: str,
        attempt_number: int,
        dispatch_claim_started_at: datetime | None,
    ) -> bool:
        async with self.Session() as session:
            run = await lock_workflow_run_for_dispatch(
                session,
                workflow_run_id=workflow_run_id,
                organization_id=organization_id,
                attempt_number=attempt_number,
                dispatch_claim_started_at=dispatch_claim_started_at,
            )
            if run is None or run.browser_session_id != browser_session_id:
                return False
            if not await _pin_first_attempt_browser_session(
                session,
                workflow_run_id=workflow_run_id,
                organization_id=organization_id,
                browser_session_id=browser_session_id,
                attempt_number=attempt_number,
            ):
                return False
            await session.commit()
            return True

    async def claim_browser_session_retirement(
        self,
        *,
        workflow_run_id: str,
        organization_id: str,
        browser_session_id: str,
        attempt_number: int | None,
        dispatch_claim_started_at: datetime | None,
        expected_runnable_id: str | None,
        expected_runnable_type: str | None,
        expected_runnable_generation_id: str | None,
        expected_bound_workflow_permanent_id: str | None,
        expected_bound_key: str | None,
        locally_allocated: bool = False,
        expected_browser_session_id: str | None | object = _UNSET,
    ) -> bool:
        # Every retry opens a new transaction: a lost commit acknowledgement is not a rollback.
        attempted_close: tuple[datetime, str, str | None] | None = None
        for retry in range(2):
            try:
                async with self.Session() as session:
                    run = None
                    if attempt_number is not None:
                        try:
                            run = await lock_workflow_run_for_dispatch(
                                session,
                                workflow_run_id=workflow_run_id,
                                organization_id=organization_id,
                                attempt_number=attempt_number,
                                dispatch_claim_started_at=dispatch_claim_started_at,
                            )
                        except WorkflowAttemptDispatchSuperseded:
                            pass
                    browser = await session.scalar(
                        select(PersistentBrowserSessionModel)
                        .filter_by(
                            persistent_browser_session_id=browser_session_id,
                            organization_id=organization_id,
                        )
                        .with_for_update()
                        .execution_options(populate_existing=True)
                    )
                    if browser is None or browser.deleted_at is not None or browser.completed_at is not None:
                        return False
                    expected_association = (
                        browser_session_id if expected_browser_session_id is _UNSET else expected_browser_session_id
                    )
                    owner_matches = (
                        run is not None
                        and run.browser_session_id == expected_association
                        and browser.runnable_id == expected_runnable_id
                        and browser.runnable_type == expected_runnable_type
                        and browser.runnable_generation_id == expected_runnable_generation_id
                        and browser.bound_workflow_permanent_id == expected_bound_workflow_permanent_id
                        and browser.bound_key == expected_bound_key
                    )
                    references = (
                        await session.scalars(
                            select(WorkflowRunModel.workflow_run_id).where(
                                WorkflowRunModel.browser_session_id == browser_session_id,
                                WorkflowRunModel.status.not_in(
                                    [status.value for status in WorkflowRunStatus if status.is_final()]
                                ),
                            )
                        )
                    ).all()
                    pins = (
                        await session.execute(
                            select(
                                WorkflowRunAttemptModel.workflow_run_id,
                                WorkflowRunAttemptModel.attempt_number,
                                WorkflowRunAttemptModel.retry_decision,
                                WorkflowRunModel.status.label("run_status"),
                            )
                            .join(
                                WorkflowRunModel,
                                WorkflowRunModel.workflow_run_id == WorkflowRunAttemptModel.workflow_run_id,
                            )
                            .where(WorkflowRunAttemptModel.pinned_browser_session_id == browser_session_id)
                        )
                    ).all()
                    foreign_references = any(ref != workflow_run_id for ref in references) or any(
                        (pin.workflow_run_id != workflow_run_id or pin.attempt_number != attempt_number)
                        and (not WorkflowRunStatus(pin.run_status).is_final() or pin.retry_decision == "retry")
                        for pin in pins
                    )
                    any_association = await session.scalar(
                        select(WorkflowRunModel.workflow_run_id)
                        .where(WorkflowRunModel.browser_session_id == browser_session_id)
                        .limit(1)
                    )
                    orphan = (
                        locally_allocated
                        and any_association is None
                        and not references
                        and not pins
                        and browser.runnable_id is None
                        and browser.runnable_generation_id is None
                        and browser.bound_workflow_permanent_id is None
                        and browser.bound_key is None
                    )
                    # Only this invocation's exact write can reconcile a lost acknowledgement.
                    # Check its post-state before the binding/association cleared by that write.
                    if browser.close_requested_at is not None:
                        return bool(
                            attempted_close is not None
                            and to_naive_utc(browser.close_requested_at) == attempted_close[0]
                            and browser.close_reason == attempted_close[1]
                            and run is not None
                            and run.browser_session_id == attempted_close[2]
                            and not references
                            and not pins
                            and any_association is None
                            and browser.runnable_id == expected_runnable_id
                            and browser.runnable_type == expected_runnable_type
                            and browser.runnable_generation_id == expected_runnable_generation_id
                            and browser.bound_workflow_permanent_id is None
                            and browser.bound_key is None
                        )
                    if not orphan and (not owner_matches or foreign_references):
                        return False
                    if is_final_status(browser.status) and not owner_matches and not orphan:
                        return False
                    browser.close_requested_at = naive_utc_now()
                    browser.close_reason = browser.close_reason or "aborted"
                    attempted_close = (
                        browser.close_requested_at,
                        browser.close_reason,
                        None if run is None or run.browser_session_id == browser_session_id else run.browser_session_id,
                    )
                    browser.bound_workflow_permanent_id = browser.bound_key = None
                    if owner_matches:
                        if run is not None and run.browser_session_id == browser_session_id:
                            run.browser_session_id = None
                        await session.execute(
                            update(WorkflowRunAttemptModel)
                            .where(
                                WorkflowRunAttemptModel.workflow_run_id == workflow_run_id,
                                WorkflowRunAttemptModel.organization_id == organization_id,
                                WorkflowRunAttemptModel.attempt_number == attempt_number,
                                WorkflowRunAttemptModel.pinned_browser_session_id == browser_session_id,
                            )
                            .values(pinned_browser_session_id=None)
                        )
                    await session.commit()
                    return True
            except Exception:
                if retry:
                    LOG.warning(
                        "Unable to establish browser retirement authority",
                        browser_session_id=browser_session_id,
                        workflow_run_id=workflow_run_id,
                        exc_info=True,
                    )
                    return False
        return False

    @db_operation("get_running_workflow_runs_info_globally")
    async def get_running_workflow_runs_info_globally(
        self,
        stale_threshold_hours: int = 24,
    ) -> tuple[int, int]:
        """
        Get information about running workflow runs across all organizations.
        Used by cleanup service to determine if cleanup should be skipped.

        Args:
            stale_threshold_hours: Workflow runs not updated for this many hours are considered stale.

        Returns:
            Tuple of (active_workflow_count, stale_workflow_count).
            Active workflows are those updated within the threshold.
            Stale workflows are those not updated within the threshold but still in running status.
        """
        async with self.Session() as session:
            running_statuses = [
                WorkflowRunStatus.created,
                WorkflowRunStatus.queued,
                WorkflowRunStatus.running,
                WorkflowRunStatus.paused,
            ]
            stale_cutoff = naive_utc_now() - timedelta(hours=stale_threshold_hours)

            # Count active workflow runs (recently updated)
            active_query = (
                select(func.count())
                .select_from(WorkflowRunModel)
                .filter(WorkflowRunModel.status.in_(running_statuses))
                .filter(WorkflowRunModel.modified_at >= stale_cutoff)
            )
            active_count = (await session.execute(active_query)).scalar_one()

            # Count stale workflow runs (not updated for a long time)
            stale_query = (
                select(func.count())
                .select_from(WorkflowRunModel)
                .filter(WorkflowRunModel.status.in_(running_statuses))
                .filter(WorkflowRunModel.modified_at < stale_cutoff)
            )
            stale_count = (await session.execute(stale_query)).scalar_one()

            return (active_count, stale_count)

    @db_operation("create_workflow_run", expected_errors=(OTPRequestAlreadyBoundError,))
    async def create_workflow_run(
        self,
        workflow_permanent_id: str,
        workflow_id: str,
        organization_id: str,
        browser_session_id: str | None = None,
        browser_profile_id: str | None = None,
        reuse_browser_session: bool | None = None,
        reuse_bound_key: str | None = None,
        proxy_location: ProxyLocationInput = None,
        webhook_callback_url: str | None = None,
        totp_verification_url: str | None = None,
        totp_identifier: str | None = None,
        otp_request_id: str | None = None,
        parent_workflow_run_id: str | None = None,
        max_screenshot_scrolling_times: int | None = None,
        max_elapsed_time_minutes: int | None = None,
        extra_http_headers: dict[str, str] | None = None,
        cdp_connect_headers: dict[str, str] | None = None,
        browser_address: str | None = None,
        sequential_key: str | None = None,
        sequential_credential_id: str | None = None,
        run_with: str | None = None,
        browser_type: str | None = None,
        debug_session_id: str | None = None,
        ai_fallback: bool | None = None,
        code_gen: bool | None = None,
        workflow_run_id: str | None = None,
        trigger_type: WorkflowRunTriggerType | None = None,
        workflow_schedule_id: str | None = None,
        retried_from_workflow_run_id: str | None = None,
        fallback_attempt: int | None = None,
        ignore_inherited_workflow_system_prompt: bool = False,
        copilot_session_id: str | None = None,
        start_fresh_browser: bool | None = None,
        created_by: str | None = None,
        requested_by: str | None = None,
        workflow_definition_sha256: str | None = None,
        browser_settings: BrowserSettings | None = None,
        authority_workflow: Workflow | None = None,
    ) -> WorkflowRun:
        async with self.Session() as session:
            kwargs: dict[str, Any] = {}
            if parent_workflow_run_id is not None:
                owner = (
                    await session.execute(
                        select(WorkflowRunModel.organization_id, WorkflowRunModel.otp_request_id).where(
                            WorkflowRunModel.workflow_run_id == parent_workflow_run_id
                        )
                    )
                ).one_or_none()
                owner_organization_id = owner.organization_id if owner is not None else None
                owner_marker = owner.otp_request_id if owner is not None else None
                if owner_organization_id != organization_id and (
                    owner_marker is not None or otp_request_id is not None
                ):
                    raise ValueError("Strict workflow run organization does not match its parent owner")
                if owner_organization_id == organization_id and otp_request_id is None:
                    otp_request_id = owner_marker
                elif otp_request_id is not None and otp_request_id != owner_marker:
                    raise ValueError("Workflow run OTP request marker does not match its parent owner")
            if otp_request_id is not None and parent_workflow_run_id is None:
                existing_binding = await session.get(OTPRequestBindingModel, (organization_id, otp_request_id))
                if existing_binding is not None:
                    raise _bound_otp_request_error(existing_binding)
            if workflow_run_id is not None:
                kwargs["workflow_run_id"] = workflow_run_id
            if retried_from_workflow_run_id is not None and created_by is None and requested_by is None:
                # A retry is started outside the request, so it runs as whoever started the run it retries.
                source = (
                    await session.execute(
                        select(WorkflowRunModel.created_by, WorkflowRunModel.requested_by).where(
                            WorkflowRunModel.workflow_run_id == retried_from_workflow_run_id,
                            WorkflowRunModel.organization_id == organization_id,
                        )
                    )
                ).first()
                if source is not None:
                    created_by, requested_by = source
            if browser_settings is not None and requested_timezone_id(browser_settings) is not None:
                kwargs["browser_settings"] = browser_settings.model_dump(mode="json")
            principal = get_request_principal()
            api_key_actor = api_key_actor_id(organization_id)
            if principal is not None and (
                principal.auth_kind == AuthKind.member_api_key or principal.api_key_access_mode == "scoped"
            ):
                requested_by = key_requester_id(principal, organization_id)
                if principal.auth_kind == AuthKind.member_api_key:
                    created_by = principal.user_id
            # Every marked workflow row is reserved as soon as its binding is inherited or inserted. Persisting it as
            # timestamp-free `running` keeps base-version repair workers (which scan only created/queued rows) from
            # reconstructing either a root or a TriggerWorkflowBlock child without its marker. The actual execution
            # transition still stamps started_at; an async child first records its Temporal routing and queued_at.
            initial_status = WorkflowRunStatus.running if otp_request_id is not None else WorkflowRunStatus.created
            workflow_run = WorkflowRunModel(
                workflow_permanent_id=workflow_permanent_id,
                workflow_id=workflow_id,
                organization_id=organization_id,
                browser_session_id=browser_session_id,
                browser_profile_id=browser_profile_id,
                start_fresh_browser=start_fresh_browser,
                reuse_browser_session=reuse_browser_session,
                reuse_bound_key=reuse_bound_key,
                workflow_definition_sha256=workflow_definition_sha256,
                proxy_location=serialize_proxy_location(proxy_location),
                status=initial_status.value,
                setup_completed=trigger_type != WorkflowRunTriggerType.event,
                webhook_callback_url=webhook_callback_url,
                totp_verification_url=totp_verification_url,
                totp_identifier=totp_identifier,
                otp_request_id=otp_request_id,
                parent_workflow_run_id=parent_workflow_run_id,
                max_screenshot_scrolling_times=max_screenshot_scrolling_times,
                max_elapsed_time_minutes=max_elapsed_time_minutes,
                extra_http_headers=extra_http_headers,
                cdp_connect_headers=cdp_connect_headers,
                browser_address=browser_address,
                sequential_key=sequential_key,
                sequential_credential_id=sequential_credential_id,
                run_with=run_with,
                browser_type=browser_type,
                debug_session_id=debug_session_id,
                ai_fallback=ai_fallback,
                code_gen=code_gen,
                trigger_type=trigger_type.value if trigger_type else None,
                workflow_schedule_id=workflow_schedule_id,
                retried_from_workflow_run_id=retried_from_workflow_run_id,
                fallback_attempt=fallback_attempt,
                ignore_inherited_workflow_system_prompt=ignore_inherited_workflow_system_prompt,
                ember_session_id=copilot_session_id,
                created_by=created_by,
                # created_by names who to show; run start judges the actor that authorized the request instead.
                requested_by=requested_by or api_key_actor,
                **kwargs,
            )
            session.add(workflow_run)
            # The flush already holds what a post-commit refresh would reread: Python defaults are set at flush and
            # any server default returns through the INSERT. Only a trigger could differ; add a refresh if one lands.
            await session.flush()
            if authority_workflow is not None:
                await app.AGENT_FUNCTION.capture_workflow_run_authority(session, workflow_run, authority_workflow)
            if otp_request_id is not None and parent_workflow_run_id is None:
                try:
                    session.add(
                        OTPRequestBindingModel(
                            organization_id=organization_id,
                            otp_request_id=otp_request_id,
                            owner_type="workflow_run",
                            owner_workflow_run_id=workflow_run.workflow_run_id,
                            owner_store="workflow_runs",
                        )
                    )
                    await session.flush()
                except IntegrityError as exc:
                    if not _is_duplicate_otp_request_binding(exc):
                        raise
                    await session.rollback()
                    existing_binding = await session.get(OTPRequestBindingModel, (organization_id, otp_request_id))
                    if existing_binding is None:
                        raise
                    raise _bound_otp_request_error(existing_binding) from exc
            created = convert_to_workflow_run(workflow_run)
            await session.commit()
            return created

    @db_operation("record_workflow_run_browser_settings_receipt")
    async def record_workflow_run_browser_settings_receipt(
        self, workflow_run_id: str, organization_id: str, receipt: BrowserSettingsReceipt
    ) -> bool:
        async with self.Session() as session:
            result = await session.execute(
                update(WorkflowRunModel)
                .where(WorkflowRunModel.workflow_run_id == workflow_run_id)
                .where(WorkflowRunModel.organization_id == organization_id)
                .where(browser_settings_receipt_replaceable(WorkflowRunModel.browser_settings_receipt, receipt))
                .values(
                    browser_settings_receipt=receipt.model_dump(mode="json"),
                    modified_at=WorkflowRunModel.modified_at,
                )
            )
            await session.commit()
            return bool(result.rowcount)

    @db_operation("get_workflow_run_retried_by")
    async def get_workflow_run_retried_by(self, workflow_run_id: str, organization_id: str) -> str | None:
        async with self.Session() as session:
            query = (
                select(WorkflowRunModel.workflow_run_id)
                .where(WorkflowRunModel.retried_from_workflow_run_id == workflow_run_id)
                .where(WorkflowRunModel.organization_id == organization_id)
                .order_by(WorkflowRunModel.created_at.desc())
                .limit(1)
            )
            return (await session.scalars(query)).first()

    @db_operation("update_workflow_run_routing")
    async def update_workflow_run_routing(self, workflow_run_id: str, task_queue: str, target_cluster: str) -> None:
        """Record the latest selected destination without refreshing lifecycle or reaper clocks."""
        async with self.Session() as session:
            await session.execute(
                update(WorkflowRunModel)
                .where(WorkflowRunModel.workflow_run_id == workflow_run_id)
                .values(
                    task_queue=task_queue,
                    target_cluster=target_cluster,
                    modified_at=WorkflowRunModel.modified_at,
                )
            )
            await session.commit()

    @db_operation("claim_final_webhook_delivery")
    async def claim_final_webhook_delivery(
        self,
        workflow_run_id: str,
        *,
        expected_status: WorkflowRunStatus,
        expected_finished_at: datetime,
        stale_before: datetime,
    ) -> datetime | None:
        """Claim this terminal execution's one final webhook send; None means another sender holds it."""
        claimed_at = naive_utc_now()
        async with self.Session() as session:
            result = await session.execute(
                update(WorkflowRunModel)
                .where(
                    WorkflowRunModel.workflow_run_id == workflow_run_id,
                    WorkflowRunModel.status == expected_status,
                    WorkflowRunModel.finished_at == to_naive_utc(expected_finished_at),
                    _final_webhook_claim_is_free(stale_before),
                )
                .values(webhook_delivery_finalized_at=claimed_at, modified_at=WorkflowRunModel.modified_at)
            )
            await session.commit()
        return claimed_at if result.rowcount == 1 else None

    @db_operation("final_webhook_delivery_claim_is_free")
    async def final_webhook_delivery_claim_is_free(self, workflow_run_id: str, *, stale_before: datetime) -> bool:
        async with self.Session() as session:
            free_run_id = await session.scalar(
                select(WorkflowRunModel.workflow_run_id).where(
                    WorkflowRunModel.workflow_run_id == workflow_run_id,
                    _final_webhook_claim_is_free(stale_before),
                )
            )
        return free_run_id is not None

    @db_operation("get_final_webhook_delivery_state")
    async def get_final_webhook_delivery_state(self, workflow_run_id: str) -> FinalWebhookDeliveryState | None:
        async with self.Session() as session:
            row = (
                await session.execute(
                    select(
                        WorkflowRunModel.webhook_delivery_status, WorkflowRunModel.webhook_delivery_finalized_at
                    ).where(WorkflowRunModel.workflow_run_id == workflow_run_id)
                )
            ).first()
        if row is None:
            return None
        return FinalWebhookDeliveryState(
            status=row.webhook_delivery_status, finalized_at=row.webhook_delivery_finalized_at
        )

    @db_operation("release_final_webhook_delivery_claim")
    async def release_final_webhook_delivery_claim(self, workflow_run_id: str, *, claimed_at: datetime) -> None:
        async with self.Session() as session:
            await session.execute(
                update(WorkflowRunModel)
                .where(
                    WorkflowRunModel.workflow_run_id == workflow_run_id,
                    WorkflowRunModel.webhook_delivery_status.is_(None),
                    WorkflowRunModel.webhook_delivery_finalized_at == claimed_at,
                )
                .values(webhook_delivery_finalized_at=None, modified_at=WorkflowRunModel.modified_at)
            )
            await session.commit()

    @db_operation("update_workflow_webhook_delivery")
    async def update_workflow_webhook_delivery(
        self,
        workflow_run_id: str,
        *,
        expected_status: WorkflowRunStatus | None,
        expected_finished_at: datetime | None,
        webhook_failure_reason: str | None = None,
        webhook_delivery_status: WebhookDeliveryStatus | None = None,
        webhook_delivery_finalized_at: datetime | None = None,
    ) -> bool:
        # A run ID survives reset; only an exact terminal execution may record its delivery.
        if expected_status is None or not expected_status.is_final() or expected_finished_at is None:
            return False
        async with self.Session() as session:
            run = await session.scalar(
                select(WorkflowRunModel)
                .where(
                    WorkflowRunModel.workflow_run_id == workflow_run_id,
                    WorkflowRunModel.status == expected_status,
                    WorkflowRunModel.finished_at == to_naive_utc(expected_finished_at),
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if run is None:
                return False
            if webhook_failure_reason is not None:
                run.webhook_failure_reason = webhook_failure_reason
            if webhook_delivery_status is not None:
                resolved = resolve_webhook_delivery_projection(run.webhook_delivery_status, webhook_delivery_status)
                if resolved != run.webhook_delivery_status:
                    run.webhook_delivery_status = resolved
                    run.webhook_delivery_finalized_at = to_naive_utc(webhook_delivery_finalized_at) or naive_utc_now()
            await session.commit()
            return True

    @db_operation("update_workflow_run")
    async def update_workflow_run(
        self,
        workflow_run_id: str,
        status: WorkflowRunStatus | None = None,
        failure_reason: str | None = None,
        webhook_failure_reason: str | None = None,
        # Omission preserves the projection; explicit None clears it for a reset.
        webhook_delivery_status: WebhookDeliveryStatus | None | object = _UNSET,
        webhook_delivery_finalized_at: datetime | None | object = _UNSET,
        ai_fallback_triggered: bool | None = None,
        script_id: str | None = None,
        script_revision_id: str | None = None,
        job_id: str | None = None,
        run_with: str | None = None,
        sequential_key: str | None = None,
        sequential_credential_id: str | None = None,
        ai_fallback: bool | None = None,
        depends_on_workflow_run_id: str | None = None,
        browser_session_id: str | None = None,
        reuse_browser_session: bool | None = None,
        browser_runtime: str | None = None,
        waiting_for_verification_code: bool | None = None,
        verification_code_identifier: str | None = None,
        verification_code_polling_started_at: datetime | None = None,
        # Sentinel-guarded because False is a meaningful pin, not "leave unchanged".
        secure_runner_pinned: bool | None | object = _UNSET,
        browser_profile_id: str | None | object = _UNSET,
        browser_seed_source: str | None | object = _UNSET,
        browser_sink_profile_id: str | None | object = _UNSET,
        proxy_location: ProxyLocationInput | object = _UNSET,
        browser_address: str | None = None,
        extra_http_headers: dict[str, str] | None = None,
        cdp_connect_headers: dict[str, str] | None = None,
        failure_category: list[dict[str, Any]] | None = None,
        started_at: datetime | None | object = _UNSET,
        queued_at: datetime | None | object = _UNSET,
        finished_at: datetime | None | object = _UNSET,
        setup_completed: bool | None = None,
    ) -> WorkflowRun:
        async with self.Session() as session:
            query = select(WorkflowRunModel).filter_by(workflow_run_id=workflow_run_id)
            if webhook_delivery_status is not _UNSET:
                # Lock and refresh even a bound session's cached row before merging or clearing the projection.
                query = query.with_for_update().execution_options(populate_existing=True)
            workflow_run = (await session.scalars(query)).first()
            if workflow_run:
                if setup_completed is not None:
                    workflow_run.setup_completed = setup_completed
                if status:
                    workflow_run.status = status
                if status and status == WorkflowRunStatus.queued and workflow_run.queued_at is None:
                    workflow_run.queued_at = await _first_queued_at(
                        session, workflow_run, sequential_credential_id=sequential_credential_id
                    )
                if status and status == WorkflowRunStatus.running and workflow_run.started_at is None:
                    workflow_run.started_at = naive_utc_now()
                if status and status.is_final() and workflow_run.finished_at is None:
                    workflow_run.finished_at = naive_utc_now()
                if failure_reason:
                    workflow_run.failure_reason = scrub_run_text(failure_reason, workflow_run_id)
                if webhook_failure_reason is not None:
                    workflow_run.webhook_failure_reason = webhook_failure_reason
                if webhook_delivery_status is not _UNSET:
                    if webhook_delivery_status is None:
                        workflow_run.webhook_delivery_status = None
                        workflow_run.webhook_delivery_finalized_at = None
                    else:
                        resolved_delivery_status = resolve_webhook_delivery_projection(
                            workflow_run.webhook_delivery_status,
                            typing_cast(WebhookDeliveryStatus, webhook_delivery_status),
                        )
                        if resolved_delivery_status != workflow_run.webhook_delivery_status:
                            workflow_run.webhook_delivery_status = resolved_delivery_status
                            finalized = (
                                naive_utc_now()
                                if webhook_delivery_finalized_at is _UNSET or webhook_delivery_finalized_at is None
                                else webhook_delivery_finalized_at
                            )
                            workflow_run.webhook_delivery_finalized_at = typing_cast(datetime, finalized)
                if ai_fallback_triggered is not None or script_id is not None or script_revision_id is not None:
                    workflow_run.script_run = _merge_script_run(
                        existing=workflow_run.script_run,
                        ai_fallback_triggered=ai_fallback_triggered,
                        script_id=script_id,
                        script_revision_id=script_revision_id,
                    )
                if job_id:
                    workflow_run.job_id = job_id
                if run_with:
                    workflow_run.run_with = run_with
                if sequential_key:
                    workflow_run.sequential_key = sequential_key
                if sequential_credential_id is not None:
                    workflow_run.sequential_credential_id = sequential_credential_id
                if ai_fallback is not None:
                    workflow_run.ai_fallback = ai_fallback
                if secure_runner_pinned is not _UNSET:
                    workflow_run.secure_runner_pinned = secure_runner_pinned
                if depends_on_workflow_run_id:
                    workflow_run.depends_on_workflow_run_id = depends_on_workflow_run_id
                if browser_session_id:
                    workflow_run.browser_session_id = browser_session_id
                if reuse_browser_session is not None:
                    workflow_run.reuse_browser_session = reuse_browser_session
                if browser_runtime is not None:
                    workflow_run.browser_runtime = browser_runtime
                if browser_address:
                    workflow_run.browser_address = browser_address
                if extra_http_headers is not None:
                    workflow_run.extra_http_headers = extra_http_headers
                if cdp_connect_headers is not None:
                    workflow_run.cdp_connect_headers = cdp_connect_headers
                # 2FA verification code waiting state updates
                if waiting_for_verification_code is not None:
                    workflow_run.waiting_for_verification_code = waiting_for_verification_code
                if verification_code_identifier is not None:
                    workflow_run.verification_code_identifier = verification_code_identifier
                if verification_code_polling_started_at is not None:
                    workflow_run.verification_code_polling_started_at = verification_code_polling_started_at
                if waiting_for_verification_code is not None and not waiting_for_verification_code:
                    # Clear related fields when waiting is set to False
                    workflow_run.verification_code_identifier = None
                    workflow_run.verification_code_polling_started_at = None
                if browser_profile_id is not _UNSET:
                    workflow_run.browser_profile_id = browser_profile_id
                if browser_seed_source is not _UNSET:
                    workflow_run.browser_seed_source = typing_cast(str | None, browser_seed_source)
                if browser_sink_profile_id is not _UNSET:
                    workflow_run.browser_sink_profile_id = typing_cast(str | None, browser_sink_profile_id)
                if proxy_location is not _UNSET:
                    workflow_run.proxy_location = serialize_proxy_location(
                        typing_cast(ProxyLocationInput, proxy_location)
                    )
                if failure_category is not None:
                    workflow_run.failure_category = scrub_failure_category(failure_category, workflow_run_id)
                if status == WorkflowRunStatus.completed:
                    # Emit SQL NULL even if this session loaded NULL before a failure committed.
                    workflow_run.failure_attribution = null()
                elif status is not None and status.is_final():
                    # COALESCE must run at flush because a concurrent reset can clear the stored document.
                    # Only this write's category is safe; the loaded category can predate that reset.
                    workflow_run.failure_attribution = func.coalesce(
                        WorkflowRunModel.failure_attribution,
                        literal(
                            derive_failure_attribution(failure_category),
                            type_=WorkflowRunModel.failure_attribution.type,
                        ),
                    )
                elif status == WorkflowRunStatus.created:
                    # Reopen/reset transition: clear failure state in the same update so no stale
                    # document lingers on the non-terminal row. Otherwise a finalizer that wins a
                    # CAS during the reset window would COALESCE onto (and retain) the previous
                    # attempt's attribution instead of the newly derived one.
                    workflow_run.failure_reason = None
                    workflow_run.failure_category = null()
                    workflow_run.failure_attribution = null()
                # Explicit timestamp overrides (used when resetting workflow runs)
                if started_at is not _UNSET:
                    workflow_run.started_at = to_naive_utc(typing_cast(datetime | None, started_at))
                if queued_at is not _UNSET:
                    workflow_run.queued_at = to_naive_utc(typing_cast(datetime | None, queued_at))
                if finished_at is not _UNSET:
                    workflow_run.finished_at = to_naive_utc(typing_cast(datetime | None, finished_at))
                await session.commit()
                await save_workflow_run_logs(workflow_run_id)
                await session.refresh(workflow_run)
                return convert_to_workflow_run(workflow_run)
            else:
                raise WorkflowRunNotFound(workflow_run_id)

    @db_operation("set_final_failure_diagnostic")
    async def set_final_failure_diagnostic(
        self,
        workflow_run_id: str,
        organization_id: str,
        finished_at: datetime | None,
        attempt_number: int,
        entry: dict[str, Any],
    ) -> WorkflowRun | None:
        """Add a reporting-only failure_category entry to the failed attempt that produced it; None once the run was
        reset or a newer attempt exists, so a late cleanup cannot write onto a newer execution, and when the run has no
        classifier primary, which the entry would otherwise become."""
        async with self.Session() as session:
            run = (
                await session.scalars(
                    select(WorkflowRunModel)
                    .filter_by(workflow_run_id=workflow_run_id, organization_id=organization_id)
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).first()
            if (
                run is None
                or run.status not in DIAGNOSABLE_FAILURE_STATUSES
                or run.finished_at != finished_at
                or not has_classifier_primary(run.failure_category)
            ):
                return None
            newer_attempt = await session.scalar(
                select(WorkflowRunAttemptModel.attempt_number)
                .where(WorkflowRunAttemptModel.workflow_run_id == workflow_run_id)
                .where(WorkflowRunAttemptModel.attempt_number > attempt_number)
                .limit(1)
            )
            if newer_attempt is not None:
                return None
            run.failure_category = scrub_failure_category(
                with_diagnostic_entry(run.failure_category, entry), run.workflow_run_id
            )
            await session.commit()
            await session.refresh(run)
            return convert_to_workflow_run(run)

    async def _locked_failed_attempt(
        self,
        session: Any,
        workflow_run_id: str,
        organization_id: str,
        finished_at: datetime | None,
        attempt_number: int,
    ) -> WorkflowRunModel | None:
        run = (
            await session.scalars(
                select(WorkflowRunModel)
                .filter_by(workflow_run_id=workflow_run_id, organization_id=organization_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).first()
        if run is None or run.status not in DIAGNOSABLE_FAILURE_STATUSES or run.finished_at != finished_at:
            return None
        newer_attempt = await session.scalar(
            select(WorkflowRunAttemptModel.attempt_number)
            .where(WorkflowRunAttemptModel.workflow_run_id == workflow_run_id)
            .where(WorkflowRunAttemptModel.attempt_number > attempt_number)
            .limit(1)
        )
        return None if newer_attempt is not None else run

    async def _mapping_source_is_current(
        self, session: Any, run: WorkflowRunModel, attempt_number: int, source: dict[str, Any]
    ) -> bool:
        """Whether the row the match read its mapping from still belongs to this failed attempt and still holds that
        mapping. Locked after the run row, in the same order at claim and result."""
        mapping: dict[str, str] | None = None
        if source.get("kind") == "task":
            task = (
                await session.scalars(
                    select(TaskModel)
                    .filter_by(
                        task_id=source.get("root"),
                        organization_id=run.organization_id,
                        workflow_run_id=run.workflow_run_id,
                    )
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).first()
            # Attempt-1 tasks written before attempts were numbered carry no attempt number.
            if (
                task is None
                or task.status not in DIAGNOSABLE_FAILURE_STATUSES
                or not (task.attempt_number == attempt_number or (attempt_number == 1 and task.attempt_number is None))
            ):
                return False
            mapping = task.error_code_mapping
        elif source.get("kind") == "task_v2":
            root = (
                await session.scalars(
                    select(TaskV2Model)
                    .filter_by(
                        observer_cruise_id=source.get("root"),
                        organization_id=run.organization_id,
                        workflow_run_id=run.workflow_run_id,
                    )
                    .with_for_update()
                    .execution_options(populate_existing=True)
                )
            ).first()
            if root is None:
                return False
            mapping = root.error_code_mapping
        else:
            return False
        return mapping is not None and final_har_user_mapping_digest(mapping) == source.get("mapping")

    @db_operation("claim_final_har_user_match")
    async def claim_final_har_user_match(
        self,
        workflow_run_id: str,
        organization_id: str,
        finished_at: datetime | None,
        attempt_number: int,
        identity: dict[str, Any],
        source: dict[str, Any],
    ) -> bool:
        """Spend the failed attempt's one final-recording match before its request; a run without a classifier
        primary may hold it too, since the entry carries no category. False when spent, when the run moved on, or
        when ``source`` no longer belongs to this attempt with that mapping."""
        async with self.Session() as session:
            run = await self._locked_failed_attempt(
                session, workflow_run_id, organization_id, finished_at, attempt_number
            )
            if run is None or final_har_user_match_spent(run.failure_category, identity):
                return False
            if not await self._mapping_source_is_current(session, run, attempt_number, source):
                return False
            run.failure_category = scrub_failure_category(
                with_final_har_user_match_claim(run.failure_category, identity, source), run.workflow_run_id
            )
            await session.commit()
            return True

    @db_operation("record_final_har_user_match")
    async def record_final_har_user_match(
        self,
        workflow_run_id: str,
        organization_id: str,
        finished_at: datetime | None,
        attempt_number: int,
        identity: dict[str, Any],
        source: dict[str, Any],
        user_errors: list[dict[str, Any]],
    ) -> WorkflowRun | None:
        """Store the claimed match's rows; None, leaving the claim spent, once the run or its mapping source moved."""
        async with self.Session() as session:
            run = await self._locked_failed_attempt(
                session, workflow_run_id, organization_id, finished_at, attempt_number
            )
            if run is None or not final_har_user_match_claimed(run.failure_category, identity, source):
                return None
            if not await self._mapping_source_is_current(session, run, attempt_number, source):
                return None
            run.failure_category = scrub_failure_category(
                with_final_har_user_match_result(run.failure_category, identity, source, [], user_errors),
                run.workflow_run_id,
            )
            await session.commit()
            await session.refresh(run)
            return convert_to_workflow_run(run)

    @db_operation("compare_and_set_reuse_admission")
    async def compare_and_set_reuse_admission(
        self,
        *,
        workflow_run_id: str,
        effective_reuse: bool,
        reuse_bound_key: str,
    ) -> WorkflowRun:
        """Persist one immutable reuse-admission tuple, or adopt the tuple that won the race."""
        async with self.Session() as session:
            statement = (
                update(WorkflowRunModel)
                .where(
                    WorkflowRunModel.workflow_run_id == workflow_run_id,
                    or_(
                        WorkflowRunModel.reuse_bound_key.is_(None),
                        and_(
                            WorkflowRunModel.reuse_bound_key == reuse_bound_key,
                            WorkflowRunModel.reuse_browser_session == effective_reuse,
                        ),
                    ),
                )
                .values(
                    reuse_browser_session=effective_reuse,
                    reuse_bound_key=reuse_bound_key,
                )
                .returning(WorkflowRunModel)
            )
            workflow_run = (await session.scalars(statement)).first()
            if workflow_run is not None:
                converted = convert_to_workflow_run(workflow_run)
                await session.commit()
                return converted

            stored = (
                await session.scalars(select(WorkflowRunModel).filter_by(workflow_run_id=workflow_run_id))
            ).first()
            if stored is None:
                raise WorkflowRunNotFound(workflow_run_id)
            return convert_to_workflow_run(stored)

    @db_operation("increment_workflow_run_credits")
    async def increment_workflow_run_credits(
        self,
        workflow_run_id: str,
        credits: int,
        is_cached: bool = False,
        topup_credits: int = 0,
    ) -> None:
        col = WorkflowRunModel.cached_credits_used if is_cached else WorkflowRunModel.credits_used
        values: dict = {col: func.coalesce(col, 0) + credits}
        if topup_credits:
            topup_col = WorkflowRunModel.topup_credits_used
            values[topup_col] = func.coalesce(topup_col, 0) + topup_credits
        async with self.Session() as session:
            result = await session.execute(
                update(WorkflowRunModel).where(WorkflowRunModel.workflow_run_id == workflow_run_id).values(values)
            )
            if result.rowcount == 0:
                LOG.warning(
                    "increment_workflow_run_credits matched no rows",
                    workflow_run_id=workflow_run_id,
                    credits=credits,
                    is_cached=is_cached,
                )
            await session.commit()

    @db_operation("update_workflow_run_if_not_final")
    async def update_workflow_run_if_not_final(
        self,
        workflow_run_id: str,
        status: WorkflowRunStatus,
        failure_reason: str | None = None,
        run_with: str | None = None,
        ai_fallback: bool | None = None,
        failure_category: list[dict[str, Any]] | None = None,
        only_from: Sequence[WorkflowRunStatus] | None = None,
        job_id: str | None = None,
        depends_on_workflow_run_id: str | None = None,
        workflow_definition_sha256: str | None = None,
        require_latest_attempt_number: int | None = None,
        audit_actor: RequestPrincipal | None = None,
        on_transition: Callable[[], Awaitable[None]] | None = None,
        on_committed: Callable[[], None] | None = None,
        on_confirmed_precommit_failure: Callable[[], None] | None = None,
        reserve_for_dispatch: bool = False,
        require_job_id_unset: bool = False,
    ) -> WorkflowRun | None:
        """One conditional UPDATE to ``status`` from a non-terminal state (``only_from`` narrows it), so a late
        cancel cannot clobber a finalization; None when the row was terminal or missing. Timestamps follow
        :meth:`update_workflow_run`. ``reserve_for_dispatch`` keeps a running row's ``started_at`` empty while
        recording its first queue timestamp; the activity worker stamps the actual start later. ``on_committed``
        runs synchronously once this write has won and committed. ``on_confirmed_precommit_failure`` runs only when
        the reservation work fails before commit is attempted; commit failures remain deliberately ambiguous.
        ``require_job_id_unset`` makes the routing write an exclusive dispatch claim."""
        if reserve_for_dispatch and status != WorkflowRunStatus.running:
            raise ValueError("A workflow dispatch reservation must use running status")
        non_terminal = [
            s.value for s in WorkflowRunStatus if not s.is_final() and (only_from is None or s in only_from)
        ]
        now = naive_utc_now()
        values: dict[str, Any] = {"status": status}
        if status.is_final():
            values["finished_at"] = now
        if status == WorkflowRunStatus.running and not reserve_for_dispatch:
            values["started_at"] = func.coalesce(WorkflowRunModel.started_at, now)
        if failure_reason is not None:
            values["failure_reason"] = scrub_run_text(failure_reason, workflow_run_id)
        if run_with is not None:
            values["run_with"] = run_with
        if ai_fallback is not None:
            values["ai_fallback"] = ai_fallback
        if failure_category is not None:
            values["failure_category"] = scrub_failure_category(failure_category, workflow_run_id)
        if job_id:
            values["job_id"] = job_id
        if depends_on_workflow_run_id:
            values["depends_on_workflow_run_id"] = depends_on_workflow_run_id
        if workflow_definition_sha256 is not None:
            # Only invalidate: a retry re-enters with the row as it is now while earlier attempts' block rows still
            # describe the old code, and a NULL digest (a run created before digests) cannot say what those ran.
            stored = WorkflowRunModel.workflow_definition_sha256
            values["workflow_definition_sha256"] = case(
                (and_(stored.is_not(None), stored != workflow_definition_sha256), MIXED_RUN_DEFINITION_DIGEST),
                else_=stored,
            )
        # The reopen/reset path clears attribution when it returns the row to `created`, so a
        # later terminal transition starts from SQL NULL and this COALESCE fills the freshly
        # derived document; on any row that already carries one it preserves the first writer.
        if status == WorkflowRunStatus.completed:
            # A completed CAS winner (e.g. an old completion finalizer that wins during a reset
            # window) must clear any prior failure attribution, mirroring update_workflow_run.
            values["failure_attribution"] = null()
        elif status.is_final():
            values["failure_attribution"] = func.coalesce(
                WorkflowRunModel.failure_attribution,
                literal(
                    derive_failure_attribution(failure_category),
                    type_=WorkflowRunModel.failure_attribution.type,
                ),
            )

        async with self.Session() as session:
            try:
                if status == WorkflowRunStatus.queued or reserve_for_dispatch:
                    workflow_run = (
                        await session.scalars(select(WorkflowRunModel).filter_by(workflow_run_id=workflow_run_id))
                    ).first()
                    if workflow_run is not None and workflow_run.queued_at is None:
                        values["queued_at"] = func.coalesce(
                            WorkflowRunModel.queued_at, await _first_queued_at(session, workflow_run)
                        )
                statement = update(WorkflowRunModel)
                if require_job_id_unset:
                    statement = statement.where(WorkflowRunModel.job_id.is_(None))
                if require_latest_attempt_number is not None:
                    statement = statement.where(
                        ~exists().where(
                            WorkflowRunAttemptModel.workflow_run_id == WorkflowRunModel.workflow_run_id,
                            WorkflowRunAttemptModel.attempt_number > require_latest_attempt_number,
                        )
                    )
                result = await session.execute(
                    statement.where(
                        WorkflowRunModel.workflow_run_id == workflow_run_id,
                        WorkflowRunModel.status.in_(non_terminal),
                    )
                    .values(**values)
                    .returning(WorkflowRunModel)
                    # The queued path (or a caller's ambient session) already holds this row in the identity map. The
                    # UPDATE autoflushes pending changes first, so only changes left unflushed (no_autoflush) are overwritten.
                    .execution_options(populate_existing=True)
                )
                updated = result.scalar_one_or_none()
                # Converted before the commits (this one and the one in save_workflow_run_logs) expire the row, so the
                # result is the UPDATE-time snapshot. A later concurrent write such as a cancel is not in it;
                # _execute_single_block reloads the run before each block.
                workflow_run_result = convert_to_workflow_run(updated) if updated is not None else None
            except BaseException:
                if on_confirmed_precommit_failure is not None:
                    on_confirmed_precommit_failure()
                raise
            await session.commit()
            if workflow_run_result is None:
                return None
            if on_committed is not None:
                # Before every await below: the cancel audit, the transition hook and the log save.
                on_committed()
            if status == WorkflowRunStatus.canceled and audit_actor is not None:
                await record_run_cancel_audit(
                    audit_actor, workflow_run_result.organization_id, "workflow_run", workflow_run_id
                )
            if status == WorkflowRunStatus.canceled and on_transition is not None:
                await on_transition()
            await save_workflow_run_logs(workflow_run_id)
            return workflow_run_result

    @asynccontextmanager
    async def admit_workflow_run_block_dispatch(self, workflow_run_id: str) -> AsyncIterator[WorkflowRun]:
        """Hold the workflow-run row lock through the caller's scheduler handoff."""
        async with self.Session() as session:
            workflow_run_model = (
                await session.scalars(
                    select(WorkflowRunModel).filter_by(workflow_run_id=workflow_run_id).with_for_update()
                )
            ).one_or_none()
            if workflow_run_model is None:
                raise WorkflowRunNotFound(workflow_run_id)

            yield convert_to_workflow_run(workflow_run_model)
            await session.commit()

    @db_operation("finish_preexisting_timed_out_workflow_run")
    async def finish_preexisting_timed_out_workflow_run(
        self,
        workflow_run_id: str,
        failure_reason: str | None = None,
        run_with: str | None = None,
        failure_category: list[dict[str, Any]] | None = None,
    ) -> WorkflowRun | None:
        """Finish a status-only timeout written by bulk stuck-run cleanup.

        A normal timeout transition always stamps ``finished_at``, so restricting this repair
        to unfinished ``timed_out`` rows means it only ever runs on the provisional row the
        bulk sweep produced (never a genuine finalizer's row). That ``finished_at IS NULL``
        guard is what keeps it idempotent and keeps it from touching another finalizer's
        document — so it may safely *strengthen* the bulk sweep's provisional ``unattributed``
        attribution to the typed timeout attribution it derives here.
        """
        now = naive_utc_now()
        values: dict[str, Any] = {"finished_at": now}
        if failure_reason is not None:
            values["failure_reason"] = func.coalesce(
                WorkflowRunModel.failure_reason, scrub_run_text(failure_reason, workflow_run_id)
            )
        if run_with is not None:
            values["run_with"] = func.coalesce(WorkflowRunModel.run_with, run_with)
        if failure_category is not None:
            scrubbed_category = scrub_failure_category(failure_category, workflow_run_id)
            values["failure_category"] = func.coalesce(
                WorkflowRunModel.failure_category,
                literal(scrubbed_category, type_=WorkflowRunModel.failure_category.type),
            )
        # Overwrite (strengthen) the provisional attribution the bulk sweep wrote: this repair
        # only reaches an unfinished timed_out row, so the value here is the bulk sweep's
        # provisional unattributed (or NULL), never a genuine finalizer's document. A named
        # bindparam keeps this JSON value from colliding with the failure_category literal above
        # (two anonymous JSON literals in one UPDATE clobber each other on aiosqlite).
        values["failure_attribution"] = bindparam(
            "repair_failure_attribution",
            derive_failure_attribution(failure_category),
            type_=WorkflowRunModel.failure_attribution.type,
        )

        async with self.Session() as session:
            result = await session.execute(
                update(WorkflowRunModel)
                .where(
                    WorkflowRunModel.workflow_run_id == workflow_run_id,
                    WorkflowRunModel.status == WorkflowRunStatus.timed_out.value,
                    WorkflowRunModel.finished_at.is_(None),
                )
                .values(**values)
                .returning(WorkflowRunModel.workflow_run_id)
            )
            affected = result.scalar_one_or_none()
            await session.commit()
            if affected is None:
                return None
            refreshed = (
                await session.scalars(select(WorkflowRunModel).filter_by(workflow_run_id=workflow_run_id))
            ).one()
            await save_workflow_run_logs(workflow_run_id)
            # save_workflow_run_logs reuses this session and commits, expiring `refreshed`.
            # Refresh before convert_to_workflow_run to avoid a greenlet-less lazy-load (MissingGreenlet).
            await session.refresh(refreshed)
            return convert_to_workflow_run(refreshed)

    @db_operation("merge_failure_classification")
    async def merge_failure_classification(
        self,
        workflow_run_id: str,
        status: WorkflowRunStatus,
        finished_at: datetime | None,
        merge: Callable[[list[dict[str, Any]] | None], list[dict[str, Any]] | None],
    ) -> bool:
        """Rewrite a finished run's category from the stored one under a row lock and re-derive its attribution.
        Nothing is written when ``merge`` returns None, or when the run was reset or finished again since status and
        finished_at were read."""
        async with self.Session() as session:
            row = (
                await session.scalars(
                    select(WorkflowRunModel).filter_by(workflow_run_id=workflow_run_id).with_for_update()
                )
            ).one_or_none()
            if row is None or row.status != status.value or to_naive_utc(row.finished_at) != to_naive_utc(finished_at):
                return False
            merged = merge(row.failure_category)
            if merged is None:
                return False
            row.failure_category = scrub_failure_category(merged, row.workflow_run_id)
            row.failure_attribution = derive_failure_attribution(merged)
            await session.commit()
            return True

    @db_operation("bulk_update_workflow_runs")
    async def bulk_update_workflow_runs(
        self,
        workflow_run_ids: list[str],
        status: WorkflowRunStatus | None = None,
        failure_reason: str | None = None,
        only_if_status_in: list[WorkflowRunStatus] | None = None,
        include_strict_otp_reservations_as_queued: bool = False,
    ) -> list[str]:
        """Bulk update workflow runs by their IDs.

        Args:
            workflow_run_ids: List of workflow run IDs to update
            status: Optional status to set for all workflow runs
            failure_reason: Optional failure reason to set for all workflow runs
            only_if_status_in: Optional status whitelist used as a compare-and-set guard
            include_strict_otp_reservations_as_queued: Also match marked, unstarted running reservations when queued
                is in the whitelist. Their persisted status remains the legacy-repair fence until this update wins.

        Returns:
            IDs of rows that matched the update.
        """
        if not workflow_run_ids:
            return []
        if include_strict_otp_reservations_as_queued and (
            only_if_status_in is None or WorkflowRunStatus.queued not in only_if_status_in
        ):
            raise ValueError("strict OTP reservations can only be included in a queued status guard")

        async with self.Session() as session:
            update_values: dict[str, Any] = {}
            if status:
                update_values["status"] = status.value
                if status == WorkflowRunStatus.timed_out:
                    # Stuck-run cleanup intentionally writes only a timeout marker;
                    # clear terminal metadata that may remain from the temporary
                    # terminal -> running transition used by finally blocks. The
                    # timeout activity then owns attribution, timestamps, and
                    # completion side effects through
                    # finish_preexisting_timed_out_workflow_run.
                    update_values["finished_at"] = None
                    # failure_category is cleared with SQL NULL (not Python None, which a JSON
                    # column stores as the token 'null') so the timeout repair can fill it.
                    update_values["failure_category"] = null()
                    # Persist a bounded attribution atomically with the terminal timeout rather
                    # than SQL NULL. The sweep only reselects non-terminal rows, so if the per-run
                    # repair never runs (an error between this write and the repair is swallowed),
                    # a NULL would persist forever. derive(None) is the unattributed document a
                    # stuck-run timeout warrants; only_if_status_in guarantees this row was
                    # non-terminal, so at most a stale doc from a temporary terminal->running
                    # transition is replaced, never a genuine finalizer's document.
                    update_values["failure_attribution"] = literal(
                        derive_failure_attribution(None),
                        type_=WorkflowRunModel.failure_attribution.type,
                    )
                    if failure_reason is None:
                        update_values["failure_reason"] = None
            if failure_reason:
                update_values["failure_reason"] = scrub_run_text(
                    failure_reason, workflow_run_ids[0] if len(workflow_run_ids) == 1 else None
                )

            if not update_values:
                return []

            update_stmt = update(WorkflowRunModel).where(WorkflowRunModel.workflow_run_id.in_(workflow_run_ids))
            if only_if_status_in is not None:
                status_guard = WorkflowRunModel.status.in_(
                    [eligible_status.value for eligible_status in only_if_status_in]
                )
                if include_strict_otp_reservations_as_queued:
                    status_guard = or_(status_guard, strict_otp_unstarted_reservation_clause())
                update_stmt = update_stmt.where(status_guard)
            result = await session.execute(
                update_stmt.values(**update_values).returning(WorkflowRunModel.workflow_run_id)
            )
            updated_workflow_run_ids = list(result.scalars().all())
            await session.commit()
            return updated_workflow_run_ids

    @db_operation("clear_workflow_run_failure_reason")
    async def clear_workflow_run_failure_reason(self, workflow_run_id: str, organization_id: str) -> WorkflowRun:
        async with self.Session() as session:
            # Called by reset_workflow_run after it sets the row to `created`. Clear all failure
            # state (reason, category and attribution) in one atomic update, and only while the
            # row is still that reset `created` row. The status guard means a finalizer that raced
            # in between the reset's status write and this clear — transitioning created -> a
            # non-success terminal and writing fresh category/attribution — is not clobbered.
            # Clearing failure_category too stops a later terminal transition on the reset run
            # (e.g. cancellation with no new category) from deriving attribution off a stale one.
            await session.execute(
                update(WorkflowRunModel)
                .where(
                    WorkflowRunModel.workflow_run_id == workflow_run_id,
                    WorkflowRunModel.organization_id == organization_id,
                    WorkflowRunModel.status == WorkflowRunStatus.created.value,
                )
                .values(failure_reason=None, failure_category=null(), failure_attribution=null())
            )
            await session.commit()
            workflow_run = (
                await session.scalars(
                    select(WorkflowRunModel)
                    .filter_by(workflow_run_id=workflow_run_id)
                    .filter_by(organization_id=organization_id)
                )
            ).first()
            if workflow_run is None:
                raise NotFoundError("Workflow run not found")
            return convert_to_workflow_run(workflow_run)

    @db_operation("get_all_runs")
    async def get_all_runs(
        self,
        organization_id: str,
        page: int = 1,
        page_size: int = 10,
        status: list[WorkflowRunStatus] | None = None,
        include_debugger_runs: bool = False,
        search_key: str | None = None,
        project_status_for_reads: bool = False,
    ) -> list[WorkflowRun | Task]:
        await _hidden_workflow_ids(organization_id)  # before checking out a connection
        async with self.Session() as session:
            # temporary limit to 10 pages
            if page > 10:
                return []

            limit = page * page_size

            workflow_run_query = (
                select(WorkflowRunModel, WorkflowModel.title)
                .join(WorkflowModel, WorkflowModel.workflow_id == WorkflowRunModel.workflow_id)
                .filter(WorkflowRunModel.organization_id == organization_id)
                .filter(WorkflowRunModel.parent_workflow_run_id.is_(None))
                .filter(WorkflowRunModel.ember_session_id.is_(None))
            )
            folder_access_filter = await _folder_access_filter(organization_id, WorkflowRunModel.workflow_permanent_id)
            if folder_access_filter is not None:
                workflow_run_query = workflow_run_query.where(folder_access_filter)

            if not include_debugger_runs:
                workflow_run_query = workflow_run_query.filter(WorkflowRunModel.debug_session_id.is_(None))

            if search_key:
                workflow_run_query = workflow_run_query.where(
                    self._search_key_filter(
                        search_key,
                        WorkflowRunModel.workflow_run_id,
                        [
                            WorkflowRunModel.workflow_run_id.icontains(search_key, autoescape=True),
                            *self._run_input_search_clauses(
                                search_key,
                                WorkflowRunModel.workflow_run_id,
                                WorkflowRunModel.extra_http_headers,
                            ),
                        ],
                    )
                )

            if status:
                workflow_run_query = workflow_run_query.filter(
                    workflow_run_status_for_reads_filter(status)
                    if project_status_for_reads
                    else WorkflowRunModel.status.in_(status)
                )
            workflow_run_query = workflow_run_query.order_by(WorkflowRunModel.created_at.desc()).limit(limit)
            workflow_run_query_result = (await session.execute(workflow_run_query)).all()
            workflow_runs = [
                convert_to_workflow_run(run, workflow_title=title, debug_enabled=self.debug_enabled)
                for run, title in workflow_run_query_result
            ]

            task_query = (
                select(TaskModel)
                .filter(TaskModel.organization_id == organization_id)
                .filter(TaskModel.workflow_run_id.is_(None))
            )
            if search_key:
                prefix = _runs_list_search_id_prefix(search_key)
                complete_run_id_prefix = _complete_run_id_prefix(search_key)
                if prefix == PERSISTENT_BROWSER_SESSION_ID:
                    task_query = task_query.filter(TaskModel.browser_session_id == search_key)
                elif complete_run_id_prefix == TASK_PREFIX:
                    task_query = task_query.filter(TaskModel.task_id == search_key)
                elif prefix in (BROWSER_PROFILE_PREFIX, CREDENTIAL_PREFIX) or complete_run_id_prefix:
                    task_query = task_query.filter(false())
                else:
                    # Standalone callback URLs are not part of workflow-run webhook search.
                    task_query = task_query.filter(
                        or_(
                            TaskModel.task_id.icontains(search_key, autoescape=True),
                            TaskModel.title.icontains(search_key, autoescape=True),
                            TaskModel.url.icontains(search_key, autoescape=True),
                            TaskModel.navigation_goal.icontains(search_key, autoescape=True),
                            TaskModel.data_extraction_goal.icontains(search_key, autoescape=True),
                        )
                    )
            if status:
                task_query = task_query.filter(TaskModel.status.in_(status))
            task_query = task_query.order_by(TaskModel.created_at.desc()).limit(limit)
            task_query_result = (await session.scalars(task_query)).all()
            tasks = [convert_to_task(task, debug_enabled=self.debug_enabled) for task in task_query_result]

            runs = workflow_runs + tasks

            runs.sort(key=lambda x: x.created_at, reverse=True)

            lower = (page - 1) * page_size
            upper = page * page_size

            return runs[lower:upper]

    @read_retry(log_statement_timeouts=False)
    async def get_all_runs_v2(
        self,
        organization_id: str,
        page: int = 1,
        page_size: int = 10,
        status: list[str] | None = None,
        search_key: str | None = None,
        run_type: list[str] | None = None,
        workflow_permanent_ids: list[str] | None = None,
        run_tags: Sequence[tuple[str | None, str | None]] | None = None,
        failure_category: str | None = None,
        exclude_ember_runs: bool = False,
    ) -> list[dict[str, Any]]:
        await _hidden_workflow_ids(organization_id)  # before checking out a connection
        async with self.Session() as session:

            async def execute_list_query(query: Select[Any]) -> Any:
                try:
                    return await session.execute(query)
                except StatementError as exc:
                    if is_statement_timeout(exc):
                        exc.hide_parameters = True
                    raise

            bounded_read = _is_bounded_runs_list_read(session, search_key)
            if bounded_read:
                budget_expires_at = await start_statement_budget(session, RUNS_LIST_STATEMENT_TIMEOUT_SECONDS)
            query, fallback_query = await self._all_runs_v2_queries(
                organization_id,
                status=status,
                search_key=search_key,
                run_type=run_type,
                workflow_permanent_ids=workflow_permanent_ids,
                run_tags=run_tags,
                failure_category=failure_category,
                exclude_ember_runs=exclude_ember_runs,
            )

            offset = (page - 1) * page_size
            use_fallback_merge = _merges_orphan_workflow_runs(search_key, workflow_permanent_ids)
            # Filtered merges slice task_runs and fallback workflow_runs together, so each source fetches enough rows.
            query_limit = min(page * page_size, MAX_SEARCH_FETCH_LIMIT) if use_fallback_merge else page_size
            query = query.order_by(TaskRunModel.created_at.desc()).limit(query_limit)
            if not use_fallback_merge:
                query = query.offset(offset)

            result = await execute_list_query(query)

            if use_fallback_merge:
                rows: list[RowMapping] = list(result.mappings().all())
                if fallback_query is not None:
                    fallback_query = fallback_query.order_by(WorkflowRunModel.created_at.desc()).limit(query_limit)
                    if bounded_read:
                        await reapply_statement_budget(session, budget_expires_at)
                    fallback_result = await execute_list_query(fallback_query)
                    rows.extend(fallback_result.mappings().all())
                rows.sort(key=lambda row: row["created_at"], reverse=True)
                return [dict(row) for row in rows[offset : offset + page_size]]

            return [dict(row) for row in result.mappings().all()]

    @db_operation("count_all_runs_v2", log_errors=False)
    async def count_all_runs_v2(
        self,
        organization_id: str,
        status: list[str] | None = None,
        search_key: str | None = None,
        run_type: list[str] | None = None,
        workflow_permanent_ids: list[str] | None = None,
        run_tags: Sequence[tuple[str | None, str | None]] | None = None,
        failure_category: str | None = None,
        exclude_ember_runs: bool = False,
    ) -> ListTotal:
        cap = _list_total_cap(search_key)
        await _hidden_workflow_ids(organization_id)  # before checking out a connection
        async with self.Session() as session:
            budget_expires_at = await start_list_total_budget(session)
            query, fallback_query = await self._all_runs_v2_queries(
                organization_id,
                status=status,
                search_key=search_key,
                run_type=run_type,
                workflow_permanent_ids=workflow_permanent_ids,
                run_tags=run_tags,
                failure_category=failure_category,
                exclude_ember_runs=exclude_ember_runs,
            )
            counted = await count_up_to(session, query.with_only_columns(TaskRunModel.task_run_id), cap)
            if fallback_query is not None and counted <= cap:
                # The two sources never share a run, so their counts add; past what is left of the cap only
                # one more row matters, to show the sum went over.
                await reapply_list_total_budget(session, budget_expires_at)
                counted += await count_up_to(
                    session, fallback_query.with_only_columns(WorkflowRunModel.workflow_run_id), cap - counted
                )
        return ListTotal.from_counted(counted, cap)

    async def _all_runs_v2_queries(
        self,
        organization_id: str,
        *,
        status: list[str] | None,
        search_key: str | None,
        run_type: list[str] | None,
        workflow_permanent_ids: list[str] | None,
        run_tags: Sequence[tuple[str | None, str | None]] | None,
        failure_category: str | None,
        exclude_ember_runs: bool,
    ) -> tuple[Select[Any], Select[Any] | None]:
        """The filtered, unordered and unpaged runs, shared by the page and its count. The second select is the
        workflow runs with no task_runs row that a search or workflow filter merges in, or None."""
        run_tag_subqueries = run_tag_run_id_subqueries(run_tags, organization_id)
        projected_workflow_status = workflow_run_status_for_reads_expr()
        effective_status = func.coalesce(projected_workflow_status, TaskRunModel.status)
        # task_runs.workflow_permanent_id is unreliable on legacy workflow_run rows; the joined
        # workflow_runs row carries the canonical WPID, so coalesce both before deriving anything.
        effective_wpid = func.coalesce(
            TaskRunModel.workflow_permanent_id,
            WorkflowRunModel.workflow_permanent_id,
        )
        workflow_deleted_expr = self._workflow_deleted_expr(effective_wpid, TaskRunModel.organization_id)
        # A task v2 row's run_id is the task v2 id, so its creator lives on the task's own workflow run.
        task_v2_workflow_run = WorkflowRunModel.__table__.alias()
        task_v2_created_by = (
            select(task_v2_workflow_run.c.created_by)
            .join(TaskV2Model, TaskV2Model.workflow_run_id == task_v2_workflow_run.c.workflow_run_id)
            .where(TaskV2Model.observer_cruise_id == TaskRunModel.run_id)
            .where(TaskV2Model.organization_id == TaskRunModel.organization_id)
            .scalar_subquery()
        )
        # Ember runs created before created_by was recorded carry only the session id, so the list
        # resolves both to Ember and marks every Ember run it returns.
        workflow_run_created_by = case(
            (WorkflowRunModel.ember_session_id.is_not(None), EMBER_RUN_CREATOR),
            else_=WorkflowRunModel.created_by,
        )
        created_by_expr = case(
            (TaskRunModel.task_run_type == RunType.task_v2, task_v2_created_by),
            else_=workflow_run_created_by,
        )
        # requested_by is an internal actor marker; the list exposes it only as the member who asked Ember.
        # API-key actors ("<kind>:<id>"), the org's synthetic user and the unattributed marker are not members.
        ember_requested_by = case(
            (
                and_(
                    WorkflowRunModel.ember_session_id.is_not(None),
                    ~WorkflowRunModel.requested_by.contains(":", autoescape=True),
                    WorkflowRunModel.requested_by.not_in([synthetic_user_id(organization_id), UNATTRIBUTED_TASK_ACTOR]),
                ),
                WorkflowRunModel.requested_by,
            ),
            else_=None,
        )
        # Runs from before we recorded start and end times have neither timestamp.
        # A missing start time alone does not mean the run never started.
        never_started_reason = case(
            (
                and_(WorkflowRunModel.started_at.is_(None), WorkflowRunModel.finished_at.is_not(None)),
                WorkflowRunModel.failure_reason,
            ),
            else_=None,
        ).label("failure_reason")
        query = (
            select(
                TaskRunModel.task_run_id.label("task_run_id"),
                TaskRunModel.run_id.label("run_id"),
                TaskRunModel.task_run_type.label("task_run_type"),
                effective_status.label("status"),
                TaskRunModel.title.label("title"),
                TaskRunModel.started_at.label("started_at"),
                TaskRunModel.finished_at.label("finished_at"),
                WorkflowRunModel.finished_at.label("workflow_run_finished_at"),
                TaskRunModel.created_at.label("created_at"),
                effective_wpid.label("workflow_permanent_id"),
                TaskRunModel.script_run.label("script_run"),
                WorkflowRunModel.trigger_type.label("trigger_type"),
                created_by_expr.label("created_by"),
                ember_requested_by.label("requested_by"),
                never_started_reason,
                workflow_deleted_expr,
            )
            .select_from(TaskRunModel)
            .outerjoin(
                WorkflowRunModel,
                and_(
                    TaskRunModel.task_run_type == RunType.workflow_run,
                    WorkflowRunModel.workflow_run_id == TaskRunModel.run_id,
                    WorkflowRunModel.organization_id == TaskRunModel.organization_id,
                ),
            )
            .filter(TaskRunModel.organization_id == organization_id)
            # Coalesced filter so rows with NULL task_runs.status but a set workflow_runs.status are visible.
            .filter(effective_status.isnot(None))
            .filter(TaskRunModel.parent_workflow_run_id.is_(None))
            .filter(TaskRunModel.debug_session_id.is_(None))
        )
        # A task v2 row records no workflow, and the join above skips its run, so it follows its own workflow run.
        task_v2_wpid = (
            select(task_v2_workflow_run.c.workflow_permanent_id)
            .join(TaskV2Model, TaskV2Model.workflow_run_id == task_v2_workflow_run.c.workflow_run_id)
            .where(TaskV2Model.observer_cruise_id == TaskRunModel.run_id)
            .where(TaskV2Model.organization_id == TaskRunModel.organization_id)
            .scalar_subquery()
        )
        folder_access_filter = await _folder_access_filter(
            organization_id,
            func.coalesce(effective_wpid, case((TaskRunModel.task_run_type == RunType.task_v2, task_v2_wpid))),
        )
        if folder_access_filter is not None:
            query = query.filter(folder_access_filter)

        if status:
            query = query.filter(
                or_(
                    and_(
                        WorkflowRunModel.workflow_run_id.is_not(None),
                        workflow_run_status_for_reads_filter(status),
                    ),
                    and_(
                        WorkflowRunModel.workflow_run_id.is_(None),
                        TaskRunModel.status.in_(status),
                    ),
                )
            )

        # task_run_type != workflow_run rows join WorkflowRunModel as NULL, so a category filter excludes them.
        if failure_category:
            query = query.filter(self._primary_failure_category_filter([failure_category], effective_status))

        if run_type:
            query = query.filter(TaskRunModel.task_run_type.in_(run_type))

        if exclude_ember_runs:
            # Task and task v2 rows join no workflow run here and always pass; they are never listed as Ember.
            query = query.filter(WorkflowRunModel.ember_session_id.is_(None))

        if workflow_permanent_ids:
            query = query.filter(effective_wpid.in_(workflow_permanent_ids))

        for subquery in run_tag_subqueries:
            query = query.filter(TaskRunModel.run_id.in_(subquery))

        if search_key:
            query = query.filter(
                self._search_key_filter(
                    search_key,
                    TaskRunModel.run_id,
                    [
                        TaskRunModel.searchable_text.icontains(search_key, autoescape=True),
                        TaskRunModel.run_id.icontains(search_key, autoescape=True),
                        effective_wpid.icontains(search_key, autoescape=True),
                        # task_runs.searchable_text is only title+url, so agent inputs are matched via
                        # workflow_run_parameters / extra_http_headers correlated on this run's run_id.
                        *self._run_input_search_clauses(
                            search_key,
                            TaskRunModel.run_id,
                            WorkflowRunModel.extra_http_headers,
                        ),
                    ],
                    standalone_tasks=True,
                )
            )

        # The fallback only yields workflow_run rows, so skip it when the run_type filter excludes them.
        if not _merges_orphan_workflow_runs(search_key, workflow_permanent_ids) or (
            run_type and RunType.workflow_run not in run_type
        ):
            return query, None
        task_run_exists = (
            select(1)
            .select_from(TaskRunModel)
            .where(TaskRunModel.organization_id == WorkflowRunModel.organization_id)
            .where(TaskRunModel.run_id == WorkflowRunModel.workflow_run_id)
            .correlate_except(TaskRunModel)
            .exists()
        )
        fallback_query = (
            select(
                WorkflowRunModel.workflow_run_id.label("task_run_id"),
                WorkflowRunModel.workflow_run_id.label("run_id"),
                literal(RunType.workflow_run.value).label("task_run_type"),
                workflow_run_status_for_reads_expr().label("status"),
                WorkflowModel.title.label("title"),
                WorkflowRunModel.started_at.label("started_at"),
                WorkflowRunModel.finished_at.label("finished_at"),
                WorkflowRunModel.finished_at.label("workflow_run_finished_at"),
                WorkflowRunModel.created_at.label("created_at"),
                WorkflowRunModel.workflow_permanent_id.label("workflow_permanent_id"),
                WorkflowRunModel.script_run.label("script_run"),
                WorkflowRunModel.trigger_type.label("trigger_type"),
                workflow_run_created_by.label("created_by"),
                ember_requested_by.label("requested_by"),
                never_started_reason,
                self._workflow_deleted_expr(
                    WorkflowRunModel.workflow_permanent_id,
                    WorkflowRunModel.organization_id,
                ),
            )
            .select_from(WorkflowRunModel)
            .outerjoin(WorkflowModel, WorkflowModel.workflow_id == WorkflowRunModel.workflow_id)
            .filter(WorkflowRunModel.organization_id == organization_id)
            .filter(WorkflowRunModel.parent_workflow_run_id.is_(None))
            .filter(WorkflowRunModel.debug_session_id.is_(None))
            .filter(~task_run_exists)
        )
        if folder_access_filter is not None:
            fallback_query = fallback_query.filter(
                await _folder_access_filter(organization_id, WorkflowRunModel.workflow_permanent_id)
            )
        if search_key:
            fallback_query = self._apply_workflow_run_search_key_filter(fallback_query, search_key)
        if status:
            fallback_query = fallback_query.filter(workflow_run_status_for_reads_filter(status))
        if failure_category:
            fallback_query = fallback_query.filter(self._primary_failure_category_filter([failure_category]))
        if workflow_permanent_ids:
            fallback_query = fallback_query.filter(WorkflowRunModel.workflow_permanent_id.in_(workflow_permanent_ids))
        if exclude_ember_runs:
            fallback_query = fallback_query.filter(WorkflowRunModel.ember_session_id.is_(None))
        for subquery in run_tag_subqueries:
            fallback_query = fallback_query.filter(WorkflowRunModel.workflow_run_id.in_(subquery))
        return query, fallback_query

    @read_retry()
    @db_operation("get_workflow_run", log_errors=False)
    async def get_workflow_run(
        self,
        workflow_run_id: str,
        organization_id: str | None = None,
        job_id: str | None = None,
        status: WorkflowRunStatus | None = None,
    ) -> WorkflowRun | None:
        async with self.Session() as session:
            get_workflow_run_query = select(WorkflowRunModel).filter_by(workflow_run_id=workflow_run_id)
            if organization_id:
                get_workflow_run_query = get_workflow_run_query.filter_by(organization_id=organization_id)
            if job_id:
                get_workflow_run_query = get_workflow_run_query.filter_by(job_id=job_id)
            if status:
                get_workflow_run_query = get_workflow_run_query.filter_by(status=status.value)
            if workflow_run := (await session.scalars(get_workflow_run_query)).first():
                return convert_to_workflow_run(workflow_run)
            return None

    async def get_secure_runner_pin(self, workflow_run_id: str, organization_id: str | None = None) -> bool | None:
        """The secure-runner verdict frozen onto this run, or None when it carries no pin.

        Selects the column rather than the run because ``WorkflowRun`` is a published API schema:
        carrying an internal rollout verdict on it would document the field as part of the public
        contract. None covers both "no such run" and "no pin", which the caller treats alike.
        """
        async with self.Session() as session:
            query = select(WorkflowRunModel.secure_runner_pinned).filter_by(workflow_run_id=workflow_run_id)
            if organization_id:
                query = query.filter_by(organization_id=organization_id)
            return await session.scalar(query)

    @db_operation("get_browser_runtime", log_errors=False)
    async def get_browser_runtime(self, workflow_run_id: str, organization_id: str) -> str | None:
        """Where the run's browser ran (``local``, ``pbs`` or ``vendor``), once it acquired one.

        Selects the column for the same reason as ``get_secure_runner_pin``: ``WorkflowRun`` is a published schema.
        """
        async with self.Session() as session:
            return await session.scalar(
                select(WorkflowRunModel.browser_runtime).filter_by(
                    workflow_run_id=workflow_run_id, organization_id=organization_id
                )
            )

    @db_operation("get_workflow_run_status", log_errors=False)
    async def get_workflow_run_status(
        self,
        workflow_run_id: str,
        organization_id: str | None = None,
        *,
        statement_timeout_seconds: int | None = None,
    ) -> WorkflowRunStatus | None:
        """Only the status column, with no retry and no error logging, so a caller polling it decides how a
        failed read is reported. None means no such run; the statement timeout applies on PostgreSQL only."""
        async with self.Session() as session:
            if statement_timeout_seconds and session.bind.dialect.name == "postgresql":
                # Transaction-local, so it also holds behind a transaction pooler, which gets no session timeout.
                await session.execute(
                    select(func.set_config("statement_timeout", f"{statement_timeout_seconds}s", True))
                )
            query = select(WorkflowRunModel.status).filter_by(workflow_run_id=workflow_run_id)
            if organization_id:
                query = query.filter_by(organization_id=organization_id)
            status = await session.scalar(query)
            return WorkflowRunStatus(status) if status is not None else None

    async def get_run(self, run_id: str, organization_id: str | None = None) -> WorkflowRun | None:
        """Alias satisfying the RunReader protocol."""
        return await self.get_workflow_run(run_id, organization_id=organization_id)

    @db_operation("get_queued_runs_sharing_sequential_lanes")
    async def get_queued_runs_sharing_sequential_lanes(
        self,
        workflow_run_id: str,
        limit: int = 2,
    ) -> list[WorkflowRun]:
        """Earliest queued runs a just-finished run may have been blocking: same credential,
        browser session, browser address, (workflow, sequential_key), or run_sequentially
        whole-workflow lane, queued after it, ordered by the gate's (queued_at, workflow_run_id)
        ticket. Recall-oriented: a woken run re-runs the full gate scan itself, so lanes only
        need to cover, not decide — the blocker's self_forced/debug exclusions are deliberately
        not replicated (an over-woken waiter just re-scans once). One index-eligible query per
        lane, mirroring get_blocking_sequential_workflow_run's no-de-indexing-OR shape. The
        result is bounded at lanes x limit, never truncated across lanes: a dropped lane head
        has no depends_on edge and would sleep until the fallback poll.
        """
        async with self.Session() as session:
            run = (await session.scalars(select(WorkflowRunModel).filter_by(workflow_run_id=workflow_run_id))).first()
            if run is None:
                return []

            lane_filters: list[ColumnElement[bool]] = []
            if run.sequential_credential_id:
                lane_filters.append(WorkflowRunModel.sequential_credential_id == run.sequential_credential_id)
            if run.browser_session_id:
                lane_filters.append(WorkflowRunModel.browser_session_id == run.browser_session_id)
            if run.browser_address:
                lane_filters.append(WorkflowRunModel.browser_address == run.browser_address)
            if run.sequential_key:
                lane_filters.append(
                    and_(
                        WorkflowRunModel.workflow_permanent_id == run.workflow_permanent_id,
                        WorkflowRunModel.sequential_key == run.sequential_key,
                    )
                )
            if not is_reuse_admission_off(run.reuse_bound_key) and run.reuse_bound_key is not None:
                lane_filters.append(
                    and_(
                        WorkflowRunModel.workflow_permanent_id == run.workflow_permanent_id,
                        WorkflowRunModel.reuse_bound_key == run.reuse_bound_key,
                    )
                )
            if run.workflow_id:
                run_workflow = await session.get(WorkflowModel, run.workflow_id)
                if run_workflow and run_workflow.run_sequentially:
                    lane_filters.append(
                        and_(
                            WorkflowRunModel.workflow_permanent_id == run.workflow_permanent_id,
                            or_(
                                WorkflowRunModel.browser_session_id.is_(None),
                                WorkflowRunModel.sequential_credential_id.isnot(None),
                            ),
                        )
                    )
            if not lane_filters:
                return []

            self_queued_at = run.queued_at if run.queued_at is not None else run.created_at
            candidates: dict[str, WorkflowRunModel] = {}
            for lane_filter in lane_filters:
                lane_query = (
                    select(WorkflowRunModel)
                    .filter_by(organization_id=run.organization_id, status=WorkflowRunStatus.queued)
                    .filter(WorkflowRunModel.workflow_run_id != run.workflow_run_id)
                    .filter(lane_filter)
                    .filter(WorkflowRunModel.queued_at.isnot(None))
                    .filter(
                        or_(
                            WorkflowRunModel.queued_at > self_queued_at,
                            and_(
                                WorkflowRunModel.queued_at == self_queued_at,
                                WorkflowRunModel.workflow_run_id > run.workflow_run_id,
                            ),
                        )
                    )
                    .order_by(WorkflowRunModel.queued_at.asc(), WorkflowRunModel.workflow_run_id.asc())
                    .limit(limit)
                )
                for candidate in (await session.scalars(lane_query)).all():
                    candidates.setdefault(candidate.workflow_run_id, candidate)

            ordered = sorted(candidates.values(), key=lambda r: (r.queued_at, r.workflow_run_id))
            return [convert_to_workflow_run(candidate) for candidate in ordered]

    @db_operation("get_unfinished_run_id_on_version")
    async def get_unfinished_run_id_on_version(
        self, organization_id: str, workflow_permanent_id: str, workflow_id: str
    ) -> str | None:
        async with self.Session() as session:
            return await session.scalar(
                select(WorkflowRunModel.workflow_run_id)
                .where(WorkflowRunModel.organization_id == organization_id)
                .where(WorkflowRunModel.workflow_permanent_id == workflow_permanent_id)
                .where(WorkflowRunModel.workflow_id == workflow_id)
                # The worker reads the version row at start and again for each retry attempt; a paused run resumes from
                # memory, and a run waiting out a retry delay keeps the final status its retry rule matched until its
                # next attempt queues, so it is not held. A subset of ix_workflow_runs_nonterminal_status's predicate,
                # so that partial index applies.
                .where(WorkflowRunModel.status.in_(["created", "queued", "running"]))
                .limit(1)
            )

    @db_operation("get_latest_finished_run_for_workflow_version")
    async def get_latest_finished_run_for_workflow_version(
        self, organization_id: str, workflow_permanent_id: str, workflow_id: str, created_at_start: datetime
    ) -> WorkflowRun | None:
        async with self.Session() as session:
            run = await session.scalar(
                select(WorkflowRunModel)
                .where(WorkflowRunModel.organization_id == organization_id)
                .where(WorkflowRunModel.workflow_permanent_id == workflow_permanent_id)
                .where(WorkflowRunModel.workflow_id == workflow_id)
                .where(WorkflowRunModel.parent_workflow_run_id.is_(None))
                .where(WorkflowRunModel.status.in_([status.value for status in WorkflowRunStatus if status.is_final()]))
                .where(WorkflowRunModel.created_at >= created_at_start)
                .order_by(WorkflowRunModel.created_at.desc())
                .limit(1)
            )
            return convert_to_workflow_run(run) if run is not None else None

    @db_operation("get_last_queued_workflow_run")
    async def get_last_queued_workflow_run(
        self,
        workflow_permanent_id: str,
        organization_id: str | None = None,
        sequential_key: str | None = None,
        include_browser_session_rows: bool = False,
        include_credential_composed_rows: bool = True,
    ) -> WorkflowRun | None:
        async with self.Session() as session:
            query = select(WorkflowRunModel).filter_by(workflow_permanent_id=workflow_permanent_id)
            if organization_id:
                query = query.filter_by(organization_id=organization_id)
            query = query.filter(workflow_run_status_for_reads_filter([WorkflowRunStatus.queued]))
            if sequential_key:
                query = query.filter_by(sequential_key=sequential_key)
            query = query.order_by(WorkflowRunModel.modified_at.desc()).limit(1)
            if include_browser_session_rows:
                workflow_run = (await session.scalars(query)).first()
                return convert_to_workflow_run(workflow_run) if workflow_run else None
            # Credential-composed rows occupy the manual-key/whole-workflow lane by the gate contract
            # even though they carry a browser_session_id, so a later non-credential run in that lane
            # must still see them; plain (non-credential) session rows stay excluded. Run the two
            # index-eligible lane candidates separately (not one de-indexing OR) and keep the most
            # recently modified — the same row the OR would have returned.
            legacy_query, credential_query = _noncredential_lane_variants(query)
            if not include_credential_composed_rows:
                workflow_run = (await session.scalars(legacy_query)).first()
                return convert_to_workflow_run(workflow_run) if workflow_run else None
            candidates = [
                candidate
                for candidate in (
                    (await session.scalars(legacy_query)).first(),
                    (await session.scalars(credential_query)).first(),
                )
                if candidate is not None
            ]
            if not candidates:
                return None
            workflow_run = max(candidates, key=lambda run: run.modified_at)
            return convert_to_workflow_run(workflow_run)

    @db_operation("delete_retry_history_for_reset")
    async def delete_retry_history_for_reset(self, workflow_run_id: str, organization_id: str) -> None:
        async with self.Session() as session:
            await session.execute(
                delete(WorkflowRunAttemptModel).where(
                    WorkflowRunAttemptModel.workflow_run_id == workflow_run_id,
                    WorkflowRunAttemptModel.organization_id == organization_id,
                )
            )
            await session.execute(
                delete(WorkflowRunCredentialSelectionModel).where(
                    WorkflowRunCredentialSelectionModel.organization_id == organization_id,
                    WorkflowRunCredentialSelectionModel.workflow_run_id.startswith(
                        f"{workflow_run_id}:attempt:", autoescape=True
                    ),
                )
            )
            await session.commit()

    @db_operation("queue_initial_dispatch")
    async def queue_initial_dispatch(self, workflow_run_id: str, attempt_number: int) -> bool:
        """Move a created run and its created attempt to queued in one transaction.

        False when the run is missing or no longer created or queued, so the caller must not dispatch it.
        """
        now = naive_utc_now()
        async with self.Session() as session:
            workflow_run = (
                await session.scalars(select(WorkflowRunModel).filter_by(workflow_run_id=workflow_run_id))
            ).first()
            if workflow_run is None:
                return False
            if workflow_run.status == WorkflowRunStatus.created:
                queued_at = workflow_run.queued_at or await _first_queued_at(session, workflow_run)
                # A cancel committed since the caller's read must win: the status predicate re-evaluates
                # against the latest committed row.
                moved = await session.execute(
                    update(WorkflowRunModel)
                    .where(
                        WorkflowRunModel.workflow_run_id == workflow_run_id,
                        WorkflowRunModel.status == WorkflowRunStatus.created.value,
                    )
                    .values(status=WorkflowRunStatus.queued.value, queued_at=queued_at, modified_at=now)
                )
                if moved.rowcount != 1:
                    await session.rollback()
                    return False
            elif workflow_run.status != WorkflowRunStatus.queued:
                return False
            await session.execute(
                update(WorkflowRunAttemptModel)
                .where(
                    WorkflowRunAttemptModel.workflow_run_id == workflow_run_id,
                    WorkflowRunAttemptModel.attempt_number == attempt_number,
                    WorkflowRunAttemptModel.status == "created",
                    WorkflowRunAttemptModel.started_at.is_(None),
                    WorkflowRunAttemptModel.retry_decision.is_(None),
                )
                .values(status="queued", modified_at=now)
            )
            await session.commit()
            return True

    @db_operation("prepare_next_attempt_atomic")
    async def prepare_next_attempt_atomic(
        self,
        workflow_run_id: str,
        organization_id: str,
        from_attempt: int,
        expected_status: WorkflowRunStatus | str,
        browser_session_id: str | None,
        clear_browser_address: bool = True,
        replacement_browser_address: str | None = None,
    ) -> PrepareNextAttemptResult:
        expected_status_value = (
            expected_status.value if isinstance(expected_status, WorkflowRunStatus) else expected_status
        )
        now = naive_utc_now()
        async with self.Session() as session:
            try:
                workflow_run = await session.scalar(
                    select(WorkflowRunModel)
                    .where(
                        WorkflowRunModel.workflow_run_id == workflow_run_id,
                        WorkflowRunModel.organization_id == organization_id,
                    )
                    .with_for_update()
                )
                if workflow_run is None:
                    await session.rollback()
                    return PrepareNextAttemptResult(status="failed")

                current_attempt = await session.scalar(
                    select(WorkflowRunAttemptModel)
                    .options(attempt_metadata_options(session.bind.dialect.name))
                    .where(
                        WorkflowRunAttemptModel.workflow_run_id == workflow_run_id,
                        WorkflowRunAttemptModel.organization_id == organization_id,
                        WorkflowRunAttemptModel.attempt_number == from_attempt,
                    )
                    .with_for_update()
                )

                async def read_committed_preparation() -> PrepareNextAttemptResult:
                    locked_attempt = await session.scalar(
                        select(WorkflowRunAttemptModel)
                        .options(attempt_metadata_options(session.bind.dialect.name))
                        .where(
                            WorkflowRunAttemptModel.workflow_run_id == workflow_run_id,
                            WorkflowRunAttemptModel.organization_id == organization_id,
                            WorkflowRunAttemptModel.attempt_number == from_attempt,
                        )
                        .with_for_update()
                    )
                    if locked_attempt is None or locked_attempt.next_attempt_prepared_at is None:
                        return PrepareNextAttemptResult(status="failed")

                    next_attempt = await session.scalar(
                        select(WorkflowRunAttemptModel)
                        .options(attempt_metadata_options(session.bind.dialect.name))
                        .where(
                            WorkflowRunAttemptModel.workflow_run_id == workflow_run_id,
                            WorkflowRunAttemptModel.organization_id == organization_id,
                            WorkflowRunAttemptModel.attempt_number == from_attempt + 1,
                        )
                    )
                    if next_attempt is None:
                        return PrepareNextAttemptResult(status="failed")

                    prepared_browser_session_id = (
                        next_attempt.pinned_browser_session_id
                        or locked_attempt.pinned_browser_session_id
                        or browser_session_id
                    )
                    serialized_identity = await _has_serialized_publication_identity(
                        session,
                        workflow_run,
                        browser_session_id=workflow_run.browser_session_id,
                        browser_address=workflow_run.browser_address,
                        use_existing_browser_session=False,
                    )
                    return PrepareNextAttemptResult(
                        status="already_prepared",
                        pinned_browser_session_id=prepared_browser_session_id,
                        serialized_identity=serialized_identity,
                    )

                if current_attempt is not None and current_attempt.next_attempt_prepared_at is not None:
                    next_attempt = await session.scalar(
                        select(WorkflowRunAttemptModel)
                        .options(attempt_metadata_options(session.bind.dialect.name))
                        .where(
                            WorkflowRunAttemptModel.workflow_run_id == workflow_run_id,
                            WorkflowRunAttemptModel.organization_id == organization_id,
                            WorkflowRunAttemptModel.attempt_number == from_attempt + 1,
                        )
                    )
                    if next_attempt is None:
                        await session.rollback()
                        return PrepareNextAttemptResult(status="failed")

                    current_status = await session.scalar(
                        select(WorkflowRunModel.status).where(
                            WorkflowRunModel.workflow_run_id == workflow_run_id,
                            WorkflowRunModel.organization_id == organization_id,
                        )
                    )
                    prepared_run_statuses = {
                        WorkflowRunStatus.queued.value,
                        WorkflowRunStatus.running.value,
                        *TERMINAL_STATUSES,
                    }
                    if current_status in prepared_run_statuses:
                        prepared_browser_session_id = (
                            next_attempt.pinned_browser_session_id
                            or current_attempt.pinned_browser_session_id
                            or browser_session_id
                        )
                        serialized_identity = await _has_serialized_publication_identity(
                            session,
                            workflow_run,
                            browser_session_id=workflow_run.browser_session_id,
                            browser_address=workflow_run.browser_address,
                            use_existing_browser_session=False,
                        )
                        await session.rollback()
                        return PrepareNextAttemptResult(
                            status="already_prepared",
                            pinned_browser_session_id=prepared_browser_session_id,
                            serialized_identity=serialized_identity,
                        )

                    await session.rollback()
                    return PrepareNextAttemptResult(status="failed")

                prepared = await session.execute(
                    update(WorkflowRunAttemptModel)
                    .where(
                        WorkflowRunAttemptModel.workflow_run_id == workflow_run_id,
                        WorkflowRunAttemptModel.organization_id == organization_id,
                        WorkflowRunAttemptModel.attempt_number == from_attempt,
                        WorkflowRunAttemptModel.retry_decision == "retry",
                        WorkflowRunAttemptModel.next_attempt_prepared_at.is_(None),
                    )
                    .values(next_attempt_prepared_at=now, modified_at=now)
                )
                if prepared.rowcount != 1:
                    preparation = await read_committed_preparation()
                    if preparation.status == "already_prepared":
                        await session.rollback()
                        return preparation
                    await session.rollback()
                    return PrepareNextAttemptResult(status="failed")

                browser_address = (
                    None if clear_browser_address else (replacement_browser_address or workflow_run.browser_address)
                )
                serialized_identity = await _has_serialized_publication_identity(
                    session,
                    workflow_run,
                    browser_session_id=browser_session_id,
                    browser_address=browser_address,
                    use_existing_browser_session=False,
                )
                queued_at = (
                    await _allocate_serialized_queue_ticket(
                        session,
                        organization_id=organization_id,
                        workflow_run_id=workflow_run_id,
                    )
                    if serialized_identity
                    else now
                )

                attempt_usage = {
                    "queued_at": workflow_run.queued_at.isoformat() if workflow_run.queued_at else None,
                    "browser_session_id": workflow_run.browser_session_id,
                    "credits_used": workflow_run.credits_used or 0,
                    "cached_credits_used": workflow_run.cached_credits_used or 0,
                }
                reopened_values: dict[str, object] = {
                    "status": WorkflowRunStatus.queued.value,
                    "queued_at": queued_at,
                    "started_at": None,
                    "finished_at": None,
                    "failure_reason": None,
                    "failure_category": None,
                    "failure_attribution": None,
                    "browser_session_id": browser_session_id,
                    "modified_at": now,
                }
                if clear_browser_address:
                    reopened_values["browser_address"] = None
                elif replacement_browser_address is not None:
                    reopened_values["browser_address"] = replacement_browser_address

                reopened = await session.execute(
                    update(WorkflowRunModel)
                    .where(
                        WorkflowRunModel.workflow_run_id == workflow_run_id,
                        WorkflowRunModel.organization_id == organization_id,
                        WorkflowRunModel.status == expected_status_value,
                    )
                    .values(**reopened_values)
                )
                if reopened.rowcount != 1:
                    preparation = await read_committed_preparation()
                    if preparation.status == "already_prepared":
                        await session.rollback()
                        return preparation
                    await session.rollback()
                    return PrepareNextAttemptResult(status="failed")

                assert current_attempt is not None
                # The historical attempt response reads this snapshot after the delete below,
                # so every handoff takes it; the output budget keeps the row small.
                outputs = (
                    await session.scalars(
                        select(WorkflowRunOutputParameterModel)
                        .where(WorkflowRunOutputParameterModel.workflow_run_id == workflow_run_id)
                        .order_by(WorkflowRunOutputParameterModel.created_at)
                    )
                ).all()
                snapshot = {**attempt_usage, **_bounded_interim_outputs(outputs)}
                await session.execute(
                    update(WorkflowRunAttemptModel)
                    .where(
                        WorkflowRunAttemptModel.workflow_run_id == workflow_run_id,
                        WorkflowRunAttemptModel.attempt_number == from_attempt,
                    )
                    .values(
                        browser_profile_id=workflow_run.browser_profile_id,
                        interim_side_effects_progress=merge_attempt_progress(
                            WorkflowRunAttemptModel.interim_side_effects_progress,
                            snapshot,
                            session.bind.dialect.name,
                        ),
                    )
                    .execution_options(synchronize_session=False)
                )
                await session.execute(
                    delete(WorkflowRunOutputParameterModel).where(
                        WorkflowRunOutputParameterModel.workflow_run_id == workflow_run_id,
                    )
                )
                has_credential_selections = await session.scalar(
                    select(
                        exists().where(
                            WorkflowRunCredentialSelectionModel.workflow_run_id == workflow_run_id,
                            WorkflowRunCredentialSelectionModel.organization_id == organization_id,
                        )
                    )
                )
                if has_credential_selections:
                    workflow = await session.scalar(
                        select(WorkflowModel).where(
                            WorkflowModel.workflow_id == workflow_run.workflow_id,
                            WorkflowModel.organization_id == organization_id,
                        )
                    )
                    workflow_definition = None
                    if workflow is not None:
                        try:
                            workflow_definition = load_workflow_definition(
                                workflow.workflow_definition,
                                workflow_id=workflow.workflow_id,
                                created_at=workflow.created_at,
                            )
                        except ValidationError:
                            pass
                    await clear_credential_selections_for_retry(
                        workflow_run_id,
                        organization_id,
                        from_attempt + 1,
                        workflow_definition=workflow_definition,
                        session=session,
                        browser_address_replaced=replacement_browser_address is not None,
                    )
                session.add(
                    WorkflowRunAttemptModel(
                        workflow_run_id=workflow_run_id,
                        attempt_number=from_attempt + 1,
                        organization_id=organization_id,
                        status=WorkflowRunStatus.queued.value,
                        pinned_browser_session_id=browser_session_id,
                        created_at=now,
                        modified_at=now,
                    )
                )
                await session.flush()

                await session.execute(
                    update(TaskRunModel)
                    .where(
                        TaskRunModel.run_id == workflow_run_id,
                        TaskRunModel.organization_id == organization_id,
                        TaskRunModel.task_run_type == "workflow_run",
                    )
                    .values(
                        status=WorkflowRunStatus.queued.value,
                        started_at=None,
                        finished_at=None,
                        modified_at=now,
                    )
                )
                await session.commit()
            except IntegrityError:
                await session.rollback()
                return PrepareNextAttemptResult(status="failed")
        return PrepareNextAttemptResult(
            status="inserted",
            pinned_browser_session_id=browser_session_id,
            serialized_identity=serialized_identity,
        )

    @db_operation("get_workflow_runs_by_ids")
    async def get_workflow_runs_by_ids(
        self,
        workflow_run_ids: list[str],
        workflow_permanent_id: str | None = None,
        organization_id: str | None = None,
    ) -> list[WorkflowRun]:
        if organization_id:
            await _hidden_workflow_ids(organization_id)  # before checking out a connection
        async with self.Session() as session:
            query = select(WorkflowRunModel).filter(WorkflowRunModel.workflow_run_id.in_(workflow_run_ids))
            if workflow_permanent_id:
                query = query.filter_by(workflow_permanent_id=workflow_permanent_id)
            if organization_id:
                query = query.filter_by(organization_id=organization_id)
                folder_access_filter = await _folder_access_filter(
                    organization_id, WorkflowRunModel.workflow_permanent_id
                )
                if folder_access_filter is not None:
                    query = query.where(folder_access_filter)
            workflow_runs = (await session.scalars(query)).all()
            return [convert_to_workflow_run(workflow_run) for workflow_run in workflow_runs]

    @read_retry()
    @db_operation("get_verification_code_requests", log_errors=False)
    async def get_verification_code_requests(
        self, organization_id: str, started_after: datetime, user_id: str | None = None
    ) -> list[VerificationCodeRequest]:
        await _hidden_workflow_ids(organization_id)  # before checking out a connection
        async with self.Session() as session:
            query = (
                select(
                    WorkflowRunModel.workflow_run_id,
                    WorkflowModel.title,
                    WorkflowRunModel.verification_code_polling_started_at,
                )
                .join(WorkflowModel, WorkflowModel.workflow_id == WorkflowRunModel.workflow_id)
                .where(
                    WorkflowRunModel.organization_id == organization_id,
                    WorkflowRunModel.status == WorkflowRunStatus.running.value,
                    WorkflowRunModel.waiting_for_verification_code.is_(True),
                    WorkflowRunModel.verification_code_polling_started_at > started_after,
                )
            )
            no_member = [synthetic_user_id(organization_id), UNATTRIBUTED_TASK_ACTOR, EMBER_RUN_CREATOR]
            if user_id is not None and user_id not in no_member:
                # Ember's runs name the member who asked it in requested_by. A run whose starter is not known,
                # or is a key ("<kind>:<id>"), is everybody's.
                starter = case(
                    (WorkflowRunModel.ember_session_id.is_not(None), WorkflowRunModel.requested_by),
                    else_=WorkflowRunModel.created_by,
                )
                query = query.where(
                    or_(
                        starter == user_id,
                        starter.is_(None),
                        starter.contains(":", autoescape=True),
                        starter.in_(no_member),
                    )
                )
            folder_access_filter = await _folder_access_filter(organization_id, WorkflowRunModel.workflow_permanent_id)
            if folder_access_filter is not None:
                query = query.where(folder_access_filter)
            return [
                VerificationCodeRequest(
                    workflow_run_id=run_id, workflow_title=title, verification_code_polling_started_at=started_at
                )
                for run_id, title, started_at in (await session.execute(query)).all()
            ]

    @db_operation("get_latest_group_child_run_id")
    async def get_latest_group_child_run_id(
        self,
        *,
        organization_id: str,
        workflow_permanent_id: str,
        workflow_id: str,
        workflow_parameter_id: str,
        values: Sequence[str],
        submission_key_suffix: str,
        completed_without_block_statuses: Collection[BlockStatus] | None,
    ) -> str | None:
        async with self.Session() as session:
            query = (
                select(WorkflowRunGroupItemModel.workflow_run_id)
                .select_from(WorkflowRunGroupModel)
                .join(
                    WorkflowRunGroupItemModel,
                    WorkflowRunGroupItemModel.workflow_run_group_id == WorkflowRunGroupModel.workflow_run_group_id,
                )
                .join(
                    WorkflowRunParameterModel,
                    WorkflowRunParameterModel.workflow_run_id == WorkflowRunGroupItemModel.workflow_run_id,
                )
                .filter(
                    WorkflowRunGroupModel.organization_id == organization_id,
                    WorkflowRunGroupModel.workflow_permanent_id == workflow_permanent_id,
                    WorkflowRunGroupModel.workflow_id == workflow_id,
                    WorkflowRunGroupModel.submission_key.endswith(submission_key_suffix, autoescape=True),
                    WorkflowRunParameterModel.workflow_parameter_id == workflow_parameter_id,
                    WorkflowRunParameterModel.value.in_(values),
                )
                .order_by(WorkflowRunGroupItemModel.created_at.desc())
                .limit(1)
            )
            if completed_without_block_statuses is not None:
                query = query.join(
                    WorkflowRunModel, WorkflowRunModel.workflow_run_id == WorkflowRunGroupItemModel.workflow_run_id
                ).filter(
                    WorkflowRunModel.organization_id == organization_id,
                    WorkflowRunModel.status == WorkflowRunStatus.completed.value,
                    ~exists().where(
                        WorkflowRunBlockModel.organization_id == organization_id,
                        WorkflowRunBlockModel.workflow_run_id == WorkflowRunGroupItemModel.workflow_run_id,
                        WorkflowRunBlockModel.status.in_([status.value for status in completed_without_block_statuses]),
                    ),
                )
            return await session.scalar(query)

    @db_operation("get_last_running_workflow_run")
    async def get_last_running_workflow_run(
        self,
        workflow_permanent_id: str,
        organization_id: str | None = None,
        sequential_key: str | None = None,
        include_browser_session_rows: bool = False,
        include_credential_composed_rows: bool = True,
    ) -> WorkflowRun | None:
        async with self.Session() as session:
            query = select(WorkflowRunModel).filter_by(workflow_permanent_id=workflow_permanent_id)
            if organization_id:
                query = query.filter_by(organization_id=organization_id)
            query = query.filter_by(status=WorkflowRunStatus.running)
            if sequential_key:
                query = query.filter_by(sequential_key=sequential_key)
            query = query.filter(
                WorkflowRunModel.started_at.isnot(None)
            )  # filter out workflow runs that does not have a started_at timestamp
            query = query.order_by(WorkflowRunModel.started_at.desc()).limit(1)
            if include_browser_session_rows:
                workflow_run = (await session.scalars(query)).first()
                return convert_to_workflow_run(workflow_run) if workflow_run else None
            # Same composed-lane admission as the queued lookup, split into two index-eligible lane
            # candidates instead of one de-indexing OR; keep the most recently started.
            legacy_query, credential_query = _noncredential_lane_variants(query)
            if not include_credential_composed_rows:
                workflow_run = (await session.scalars(legacy_query)).first()
                return convert_to_workflow_run(workflow_run) if workflow_run else None
            candidates = [
                candidate
                for candidate in (
                    (await session.scalars(legacy_query)).first(),
                    (await session.scalars(credential_query)).first(),
                )
                if candidate is not None and candidate.started_at is not None
            ]
            if not candidates:
                return None
            workflow_run = max(candidates, key=lambda run: run.started_at)
            return convert_to_workflow_run(workflow_run)

    @db_operation("get_blocking_sequential_workflow_run")
    async def get_blocking_sequential_workflow_run(
        self, workflow_run_id: str, *, sequential_key: str | None = None
    ) -> WorkflowRun | None:
        # Sequential-execution gate: returns the earliest-queued run that shares this run's
        # sequential identity and is still in flight (queued/running/paused) and was queued
        # before it, or None when this run is clear to start. A direct scan over all
        # same-identity runs — not a walk of one depends_on chain — so it holds when the
        # dependency graph fans out (forest) or a queued predecessor is canceled.
        # Ordering uses queued_at, not created_at: it is stamped at enqueue (before Temporal
        # submission) so it reflects submit order. The no-double-start guarantee rests on the
        # strict total order over (queued_at, workflow_run_id) below, not on any lock.
        # ``sequential_key`` asks the same question as if the run held that key.
        async with self.Session() as session:
            run = (await session.scalars(select(WorkflowRunModel).filter_by(workflow_run_id=workflow_run_id))).first()
            if run is None:
                return None

            run_sequential_key = sequential_key or run.sequential_key
            self_forced = False
            if run.browser_session_id and not run.debug_session_id:
                try:
                    persistent_browser_session = (
                        await session.scalars(
                            select(PersistentBrowserSessionModel).filter_by(
                                persistent_browser_session_id=run.browser_session_id,
                                organization_id=run.organization_id,
                            )
                        )
                    ).first()
                    self_forced = (
                        persistent_browser_session is not None
                        and persistent_browser_session.runnable_type == FORCED_WORKFLOW_SESSION_RUNNABLE_TYPE
                    )
                except Exception:
                    LOG.warning(
                        "Failed to fetch persistent browser session for runtime lane selection",
                        workflow_run_id=workflow_run_id,
                        browser_session_id=run.browser_session_id,
                        organization_id=run.organization_id,
                        exc_info=True,
                    )

            # A credential run composes lanes: it blocks on any earlier active run sharing its
            # single credential (exact equality), browser session, browser address, sequential_key,
            # or a run_sequentially workflow — one bounded SQL query, not a scan + set intersection.
            # A non-credential run keeps strict lane priority:
            # browser_session_id > browser_address > sequential_key > whole workflow.
            query = select(WorkflowRunModel).filter_by(organization_id=run.organization_id)
            credential_id = run.sequential_credential_id
            # Every published run is stamped a reuse_bound_key; an ``off:*`` sentinel means reuse was
            # declined, so only an admitted key may take the run out of the whole-workflow lane.
            reuse_admitted = run.reuse_bound_key is not None and not is_reuse_admission_off(run.reuse_bound_key)
            # Each lane candidate is an independently index-eligible query; the earliest blocker across
            # them is the run's blocker. The non-credential manual-key / whole-workflow lanes must admit
            # credential-composed predecessors, but as two separate candidates (legacy browser_session_id
            # IS NULL lane + credential lane) rather than one OR that de-indexes the sequential-key index.
            lane_queries: list[Select]
            if credential_id:
                run_workflow = await session.get(WorkflowModel, run.workflow_id) if run.workflow_id else None
                whole_workflow_sequential = bool(run_workflow and run_workflow.run_sequentially)
                lanes = [WorkflowRunModel.sequential_credential_id == credential_id]
                if not self_forced and run.browser_session_id and not run.debug_session_id:
                    lanes.append(WorkflowRunModel.browser_session_id == run.browser_session_id)
                if run.browser_address:
                    lanes.append(WorkflowRunModel.browser_address == run.browser_address)
                if whole_workflow_sequential:
                    lanes.append(
                        and_(
                            WorkflowRunModel.workflow_permanent_id == run.workflow_permanent_id,
                            or_(
                                WorkflowRunModel.browser_session_id.is_(None),
                                WorkflowRunModel.sequential_credential_id.isnot(None),
                            ),
                        )
                    )
                elif run_sequential_key:
                    lanes.append(
                        and_(
                            WorkflowRunModel.workflow_permanent_id == run.workflow_permanent_id,
                            WorkflowRunModel.sequential_key == run_sequential_key,
                            or_(
                                WorkflowRunModel.browser_session_id.is_(None),
                                WorkflowRunModel.sequential_credential_id.isnot(None),
                            ),
                        )
                    )
                lane_queries = [query.filter(or_(*lanes))]
            elif run.browser_session_id and not run.debug_session_id and not self_forced:
                lane_queries = [query.filter_by(browser_session_id=run.browser_session_id)]
            elif run.browser_address:
                lane_queries = [query.filter_by(browser_address=run.browser_address)]
            elif run_sequential_key:
                keyed = query.filter_by(
                    workflow_permanent_id=run.workflow_permanent_id,
                    sequential_key=run_sequential_key,
                )
                # A non-forced run splits the existing lane into index-eligible candidates.
                lane_queries = [keyed] if self_forced else list(_noncredential_lane_variants(keyed))
            elif reuse_admitted:
                lane_queries = []
            else:
                whole = query.filter_by(workflow_permanent_id=run.workflow_permanent_id)
                lane_queries = [whole] if self_forced else list(_noncredential_lane_variants(whole))
            if reuse_admitted:
                lane_queries.append(
                    query.filter_by(
                        workflow_permanent_id=run.workflow_permanent_id,
                        reuse_bound_key=run.reuse_bound_key,
                    )
                )

            # Sequential runs are stamped queued_at before Temporal submission; the fallback
            # only guards hand-created rows (e.g. tests) from comparing against None.
            self_queued_at = run.queued_at if run.queued_at is not None else run.created_at

            def _apply_gate_tail(lane_query: Select) -> Select:
                lane_query = lane_query.filter(
                    WorkflowRunModel.status.in_(
                        [
                            WorkflowRunStatus.queued,
                            WorkflowRunStatus.running,
                            WorkflowRunStatus.paused,
                        ]
                    )
                )
                # Safe because a sequential run is always stamped queued_at (passes through queued)
                # before it can reach running/paused, so this filter never hides a real blocker.
                lane_query = lane_query.filter(WorkflowRunModel.queued_at.isnot(None))
                lane_query = lane_query.filter(
                    or_(
                        WorkflowRunModel.queued_at < self_queued_at,
                        and_(
                            WorkflowRunModel.queued_at == self_queued_at,
                            WorkflowRunModel.workflow_run_id < run.workflow_run_id,
                        ),
                    )
                )
                return lane_query.order_by(
                    WorkflowRunModel.queued_at.asc(),
                    WorkflowRunModel.workflow_run_id.asc(),
                )

            blocker: WorkflowRunModel | None = None
            for lane_query in lane_queries:
                candidate = (await session.scalars(_apply_gate_tail(lane_query))).first()
                if candidate is not None and (
                    blocker is None
                    or (candidate.queued_at, candidate.workflow_run_id) < (blocker.queued_at, blocker.workflow_run_id)
                ):
                    blocker = candidate
            return convert_to_workflow_run(blocker) if blocker else None

    async def _get_last_workflow_run_by_filter(
        self,
        organization_id: str | None = None,
        **filters: str,
    ) -> WorkflowRun | None:
        """Get the last queued or running workflow run matching the given column filters.

        Used for browser_session_id and browser_address sequential execution.
        """
        async with self.Session() as session:
            query = select(WorkflowRunModel).filter_by(**filters)
            if organization_id:
                query = query.filter_by(organization_id=organization_id)

            # check if there's a queued run
            queue_query = query.filter_by(status=WorkflowRunStatus.queued)
            queue_query = queue_query.order_by(WorkflowRunModel.modified_at.desc())
            workflow_run = (await session.scalars(queue_query)).first()
            if workflow_run:
                return convert_to_workflow_run(workflow_run)

            # check if there's a running run
            running_query = query.filter_by(status=WorkflowRunStatus.running)
            running_query = running_query.filter(WorkflowRunModel.started_at.isnot(None))
            running_query = running_query.order_by(WorkflowRunModel.started_at.desc())
            workflow_run = (await session.scalars(running_query)).first()
            if workflow_run:
                return convert_to_workflow_run(workflow_run)
            return None

    async def get_last_workflow_run_for_browser_session(
        self,
        browser_session_id: str,
        organization_id: str | None = None,
    ) -> WorkflowRun | None:
        return await self._get_last_workflow_run_by_filter(
            organization_id=organization_id,
            browser_session_id=browser_session_id,
        )

    async def get_last_workflow_run_for_browser_address(
        self,
        browser_address: str,
        organization_id: str | None = None,
    ) -> WorkflowRun | None:
        return await self._get_last_workflow_run_by_filter(
            organization_id=organization_id,
            browser_address=browser_address,
        )

    @db_operation("get_workflows_depending_on")
    async def get_workflows_depending_on(
        self,
        workflow_run_id: str,
    ) -> list[WorkflowRun]:
        """
        Get all workflow runs that depend on the given workflow_run_id.

        Used to find workflows that should be signaled when a workflow completes,
        for sequential workflow dependency handling.

        Args:
            workflow_run_id: The workflow_run_id to find dependents for

        Returns:
            List of WorkflowRun objects that have depends_on_workflow_run_id set to workflow_run_id
        """
        async with self.Session() as session:
            query = select(WorkflowRunModel).filter_by(depends_on_workflow_run_id=workflow_run_id)
            workflow_runs = (await session.scalars(query)).all()
            return [convert_to_workflow_run(workflow_run) for workflow_run in workflow_runs]

    @staticmethod
    def _run_input_search_clauses(
        search_key: str,
        workflow_run_id_col: ColumnElement[Any],
        extra_http_headers_col: ColumnElement[Any],
    ) -> list[ColumnElement[bool]]:
        """Clauses matching a run's agent inputs: workflow_run_parameters (key/description/value)
        and extra_http_headers, correlated on the given workflow_run_id column. Self-contained
        subqueries, so they OR into either the task_runs or workflow_runs search without adding an
        implicit FROM."""
        # Match parameter key or description (only for non-deleted parameter definitions).
        # Use EXISTS to avoid duplicate rows and to keep pagination correct.
        param_key_desc_exists = exists(
            select(1)
            .select_from(WorkflowRunParameterModel)
            .join(
                WorkflowParameterModel,
                WorkflowParameterModel.workflow_parameter_id == WorkflowRunParameterModel.workflow_parameter_id,
            )
            .where(WorkflowRunParameterModel.workflow_run_id == workflow_run_id_col)
            .where(WorkflowParameterModel.deleted_at.is_(None))
            .where(
                or_(
                    WorkflowParameterModel.key.icontains(search_key, autoescape=True),
                    WorkflowParameterModel.description.icontains(search_key, autoescape=True),
                )
            )
        )
        # Match run parameter value directly (searches all values regardless of parameter definition status).
        # A secret input's value is masked everywhere it is read, so a substring match would reveal it piece by piece.
        param_value_exists = exists(
            select(1)
            .select_from(WorkflowRunParameterModel)
            .outerjoin(
                WorkflowParameterModel,
                WorkflowParameterModel.workflow_parameter_id == WorkflowRunParameterModel.workflow_parameter_id,
            )
            .where(WorkflowRunParameterModel.workflow_run_id == workflow_run_id_col)
            .where(WorkflowRunParameterModel.value.icontains(search_key, autoescape=True))
            .where(
                or_(
                    WorkflowParameterModel.sensitivity.is_(None),
                    WorkflowParameterModel.sensitivity != WorkflowParameterSensitivity.SECRET.value,
                )
            )
        )
        extra_headers_match = and_(
            extra_http_headers_col.isnot(None),
            _HeaderSearchMatch(extra_http_headers_col, bindparam(None, _contains_pattern(search_key), Text())),
        )
        access = RUN_INPUT_SEARCH_ACCESS.get()
        return [
            *([param_key_desc_exists] if access.agent_definition else []),
            *([param_value_exists, extra_headers_match] if access.run_inputs else []),
        ]

    def _run_identifier_search_clauses(
        self,
        search_key: str,
        workflow_run_id_col: ColumnElement[Any],
    ) -> list[ColumnElement[bool]]:
        """Clauses matching the identifiers attached to a run rather than its inputs. WorkflowRunModel is in
        the FROM of every search path (outer-joined on the task_runs query, primary elsewhere), so its
        columns are referenced directly; NULLs on non-workflow runs never match.

        Only a complete credential id matches a credential, and it matches by equality: a substring arm
        would cost a pattern match per scanned row of a table that already times out on large orgs. A
        credential can also reach a run as a plain input value, so these arms stay ORed with the input
        search instead of replacing it the way ``_indexed_identifier_run_ids`` does.
        """
        access = RUN_INPUT_SEARCH_ACCESS.get()
        clauses: list[ColumnElement[bool]] = (
            [WorkflowRunModel.webhook_callback_url.icontains(search_key, autoescape=True)] if access.run_inputs else []
        )
        if _runs_list_search_id_prefix(search_key) == CREDENTIAL_PREFIX:
            selection_run_id = WorkflowRunCredentialSelectionModel.workflow_run_id
            # Retries retain prior picks as <run_id>:attempt:<n>; include those picks in the run's history.
            if self._dialect_name == "sqlite":
                attempt_delimiter = func.instr(selection_run_id, ":attempt:")
                selected_run_id = case(
                    (attempt_delimiter > 0, func.substr(selection_run_id, 1, attempt_delimiter - 1)),
                    else_=selection_run_id,
                )
            else:
                selected_run_id = func.split_part(selection_run_id, ":attempt:", 1)
            selected_runs = select(selected_run_id).where(
                WorkflowRunCredentialSelectionModel.credential_id == search_key
            )
            bound_workflows = select(CredentialParameterModel.workflow_id).where(
                CredentialParameterModel.credential_id == search_key
            )
            # A pool pick or fallback override recorded for the same parameter replaced the definition's
            # credential for this run, so that parameter's binding must not match it.
            overriding_selection = exists(
                select(1)
                .select_from(WorkflowRunCredentialSelectionModel)
                .where(WorkflowRunCredentialSelectionModel.workflow_run_id == workflow_run_id_col)
                .where(WorkflowRunCredentialSelectionModel.parameter_key == CredentialParameterModel.key)
                # Nested two levels deep, so the run's table is not auto-correlated and would cross join.
                .correlate_except(WorkflowRunCredentialSelectionModel)
            )
            # An in-place definition edit closes the replaced binding's row, so a run matches only the
            # binding in force when it was created.
            bound_when_created = exists(
                select(1)
                .select_from(CredentialParameterModel)
                .where(CredentialParameterModel.workflow_id == WorkflowRunModel.workflow_id)
                .where(CredentialParameterModel.credential_id == search_key)
                .where(CredentialParameterModel.created_at <= WorkflowRunModel.created_at)
                .where(
                    or_(
                        CredentialParameterModel.deleted_at.is_(None),
                        CredentialParameterModel.deleted_at > WorkflowRunModel.created_at,
                    )
                )
                .where(~overriding_selection)
            )
            # The run's own credential picks are run settings; the definition's binding is agent content.
            if access.run_inputs:
                clauses += [
                    WorkflowRunModel.sequential_credential_id == search_key,
                    workflow_run_id_col.in_(selected_runs),
                ]
            if access.agent_definition:
                clauses.append(and_(WorkflowRunModel.workflow_id.in_(bound_workflows), bound_when_created))
        return clauses

    @staticmethod
    def _indexed_identifier_run_ids(search_key: str, *, standalone_tasks: bool) -> CompoundSelect | None:
        """Run ids carrying a complete browser profile or session id, each from an indexed equality lookup;
        None for any other search. The search filters on this set alone: ORed with the substring arms, a
        rare id would be found only by walking every run in the organization."""
        prefix = _runs_list_search_id_prefix(search_key)
        run = aliased(WorkflowRunModel)
        if prefix == BROWSER_PROFILE_PREFIX:
            return union_all(
                select(run.workflow_run_id).where(run.browser_profile_id == search_key),
                select(WorkflowRunAttemptModel.workflow_run_id).where(
                    WorkflowRunAttemptModel.browser_profile_id == search_key
                ),
            )
        if prefix != PERSISTENT_BROWSER_SESSION_ID:
            return None
        lookups = [
            select(run.workflow_run_id).where(run.browser_session_id == search_key),
            # A retry can replace the run's current session while earlier tasks retain their session.
            select(TaskModel.workflow_run_id).where(TaskModel.browser_session_id == search_key),
            select(TaskV2Model.workflow_run_id).where(TaskV2Model.browser_session_id == search_key),
        ]
        if standalone_tasks:
            # task_v1/task_v2 rows of task_runs carry their own id as run_id and have no workflow run.
            lookups += [
                select(TaskModel.task_id).where(TaskModel.browser_session_id == search_key),
                select(TaskV2Model.observer_cruise_id).where(TaskV2Model.browser_session_id == search_key),
            ]
        return union_all(*lookups)

    def _search_key_filter(
        self,
        search_key: str,
        run_id_col: ColumnElement[Any],
        substring_clauses: list[ColumnElement[bool]],
        *,
        standalone_tasks: bool = False,
    ) -> ColumnElement[bool]:
        identifier_run_ids = self._indexed_identifier_run_ids(search_key, standalone_tasks=standalone_tasks)
        if identifier_run_ids is not None:
            return run_id_col.in_(identifier_run_ids)
        # Like a browser identifier, a complete run or task id replaces the substring arms: a page of
        # them around one match walks every run in the organization.
        complete_run_id_prefix = _complete_run_id_prefix(search_key)
        if complete_run_id_prefix == WORKFLOW_RUN_PREFIX:
            return run_id_col == search_key
        if complete_run_id_prefix == TASK_PREFIX:
            task_workflow_run_id = select(TaskModel.workflow_run_id).where(TaskModel.task_id == search_key)
            if not standalone_tasks:
                return run_id_col.in_(task_workflow_run_id)
            # A standalone task's task_runs row carries the task id as its run_id.
            return run_id_col.in_(
                union_all(task_workflow_run_id, select(TaskModel.task_id).where(TaskModel.task_id == search_key))
            )
        return or_(*substring_clauses, *self._run_identifier_search_clauses(search_key, run_id_col))

    def _apply_workflow_run_search_key_filter(self, query, search_key: str | None):  # type: ignore[no-untyped-def]
        if not search_key:
            return query
        # Call only on WorkflowRunModel queries that already join WorkflowModel. The TaskRunModel query in
        # get_all_runs_v2 uses its own filter so workflow-title search cannot add an implicit workflows FROM.
        id_matches = WorkflowRunModel.workflow_run_id.icontains(search_key, autoescape=True)
        workflow_title_matches = WorkflowModel.title.icontains(search_key, autoescape=True)
        workflow_permanent_id_matches = WorkflowRunModel.workflow_permanent_id.icontains(
            search_key,
            autoescape=True,
        )
        return query.where(
            self._search_key_filter(
                search_key,
                WorkflowRunModel.workflow_run_id,
                [
                    id_matches,
                    workflow_title_matches,
                    workflow_permanent_id_matches,
                    *self._run_input_search_clauses(
                        search_key,
                        WorkflowRunModel.workflow_run_id,
                        WorkflowRunModel.extra_http_headers,
                    ),
                ],
            )
        )

    def _apply_error_code_filter(self, query, error_code: str | None, organization_id: str):  # type: ignore[no-untyped-def]
        if not error_code:
            return query

        # Keep each subquery to this org, while retaining legacy child rows with NULL org IDs.
        # The org predicate narrows GIN matches; multicolumn GIN can also use the JSONB column
        # without a condition on every indexed column. See SKY-17987.
        if self._dialect_name == "sqlite":
            # Task errors: array of objects like [{"error_code": "timeout", ...}]
            # Use json_each to iterate + json_extract to match the error_code field
            error_code_in_tasks = exists(
                select(1)
                .select_from(TaskModel)
                .where(TaskModel.workflow_run_id == WorkflowRunModel.workflow_run_id)
                .where(or_(TaskModel.organization_id == organization_id, TaskModel.organization_id.is_(None)))
                .where(
                    exists(
                        select(1)
                        .select_from(func.json_each(TaskModel.errors))
                        .where(func.json_extract(literal_column("json_each.value"), "$.error_code") == error_code)
                    )
                )
            )
            # Block errors: flat array of strings like ["timeout", "network_error"]
            error_code_in_blocks = exists(
                select(1)
                .select_from(WorkflowRunBlockModel)
                .where(WorkflowRunBlockModel.workflow_run_id == WorkflowRunModel.workflow_run_id)
                .where(
                    or_(
                        WorkflowRunBlockModel.organization_id == organization_id,
                        WorkflowRunBlockModel.organization_id.is_(None),
                    )
                )
                .where(
                    exists(
                        select(1)
                        .select_from(func.json_each(WorkflowRunBlockModel.error_codes))
                        .where(literal_column("json_each.value") == error_code)
                    )
                )
            )
        else:
            # PostgreSQL: use the same safe conversion expression as the GIN indexes.
            error_code_in_tasks = exists(
                select(1)
                .select_from(TaskModel)
                .where(TaskModel.workflow_run_id == WorkflowRunModel.workflow_run_id)
                .where(or_(TaskModel.organization_id == organization_id, TaskModel.organization_id.is_(None)))
                .where(
                    func.public.skyvern_json_to_jsonb_or_null(TaskModel.errors, type_=JSONB).contains(
                        literal([{"error_code": error_code}], type_=JSONB)
                    )
                )
            )
            error_code_in_blocks = exists(
                select(1)
                .select_from(WorkflowRunBlockModel)
                .where(WorkflowRunBlockModel.workflow_run_id == WorkflowRunModel.workflow_run_id)
                .where(
                    or_(
                        WorkflowRunBlockModel.organization_id == organization_id,
                        WorkflowRunBlockModel.organization_id.is_(None),
                    )
                )
                .where(
                    func.public.skyvern_json_to_jsonb_or_null(WorkflowRunBlockModel.error_codes, type_=JSONB).contains(
                        literal([error_code], type_=JSONB)
                    )
                )
            )
        return query.where(or_(error_code_in_tasks, error_code_in_blocks))

    @db_operation("get_workflow_runs", expected_errors=(RunsListSearchCanceled,))
    async def get_workflow_runs(
        self,
        organization_id: str,
        page: int = 1,
        page_size: int = 10,
        status: list[WorkflowRunStatus] | None = None,
        ordering: tuple[str, str] | None = None,
        search_key: str | None = None,
        error_code: str | None = None,
        created_at_start: datetime | None = None,
        created_at_end: datetime | None = None,
        project_status_for_reads: bool = False,
    ) -> list[WorkflowRun]:
        await _hidden_workflow_ids(organization_id)  # before checking out a connection
        async with self.Session() as session:
            statement_timeout_seconds: float | None = None
            if _is_bounded_runs_list_read(session, search_key):
                # Start after checkout so pool wait does not consume the connection-hold budget.
                await session.connection()
                statement_timeout_seconds = RUNS_LIST_STATEMENT_TIMEOUT_SECONDS
                await apply_statement_timeout(session, statement_timeout_seconds)
            db_page = page - 1  # offset logic is 0 based

            query = (
                select(WorkflowRunModel, WorkflowModel.title)
                .join(WorkflowModel, WorkflowModel.workflow_id == WorkflowRunModel.workflow_id)
                .filter(WorkflowRunModel.organization_id == organization_id)
                .filter(WorkflowRunModel.parent_workflow_run_id.is_(None))
                .filter(WorkflowRunModel.ember_session_id.is_(None))
            )
            folder_access_filter = await _folder_access_filter(organization_id, WorkflowRunModel.workflow_permanent_id)
            if folder_access_filter is not None:
                query = query.filter(folder_access_filter)

            query = self._apply_workflow_run_search_key_filter(query, search_key)
            query = self._apply_error_code_filter(query, error_code, organization_id)

            if status:
                query = query.filter(
                    workflow_run_status_for_reads_filter(status)
                    if project_status_for_reads
                    else WorkflowRunModel.status.in_(status)
                )
            # created_at is naive UTC; an aware bound compared as-is would shift by its offset.
            if created_at_start is not None:
                query = query.filter(WorkflowRunModel.created_at >= to_naive_utc(created_at_start))
            if created_at_end is not None:
                query = query.filter(WorkflowRunModel.created_at < to_naive_utc(created_at_end))

            allowed_ordering_fields = {
                "created_at": WorkflowRunModel.created_at,
                "status": WorkflowRunModel.status,
            }

            field, direction = ("created_at", "desc")

            if ordering and isinstance(ordering, tuple) and len(ordering) == 2:
                req_field, req_direction = ordering
                if req_field in allowed_ordering_fields and req_direction in ("asc", "desc"):
                    field, direction = req_field, req_direction

            order_column = allowed_ordering_fields[field]

            if direction == "asc":
                query = query.order_by(order_column.asc())
            else:
                query = query.order_by(order_column.desc())

            query = query.limit(page_size).offset(db_page * page_size)

            try:
                workflow_runs = (await session.execute(query)).all()
            except StatementError as exc:
                if not search_key or not is_statement_timeout(exc):
                    raise
                exc.hide_parameters = True
                raise RunsListSearchCanceled(
                    indexed_search=is_indexed_runs_list_search_key(search_key),
                    statement_timeout_seconds=statement_timeout_seconds,
                ) from exc

            return [
                convert_to_workflow_run(run, workflow_title=title, debug_enabled=self.debug_enabled)
                for run, title in workflow_runs
            ]

    @db_operation("count_recent_workflow_runs")
    async def count_recent_workflow_runs(self, workflow_permanent_id: str, organization_id: str, days: int) -> int:
        async with self.Session() as session:
            count_query = (
                select(func.count())
                .select_from(WorkflowRunModel)
                .filter(WorkflowRunModel.workflow_permanent_id == workflow_permanent_id)
                .filter(WorkflowRunModel.organization_id == organization_id)
                .filter(WorkflowRunModel.created_at >= naive_utc_now() - timedelta(days=days))
            )
            return (await session.execute(count_query)).scalar_one()

    @db_operation("get_workflow_runs_count")
    async def get_workflow_runs_count(
        self,
        organization_id: str,
        status: list[WorkflowRunStatus] | None = None,
        project_status_for_reads: bool = False,
    ) -> int:
        await _hidden_workflow_ids(organization_id)  # before checking out a connection
        async with self.Session() as session:
            count_query = (
                select(func.count())
                .select_from(WorkflowRunModel)
                .filter(WorkflowRunModel.organization_id == organization_id)
            )
            folder_access_filter = await _folder_access_filter(organization_id, WorkflowRunModel.workflow_permanent_id)
            if folder_access_filter is not None:
                count_query = count_query.where(folder_access_filter)
            if status:
                count_query = count_query.filter(
                    workflow_run_status_for_reads_filter(status)
                    if project_status_for_reads
                    else WorkflowRunModel.status.in_(status)
                )
            return (await session.execute(count_query)).scalar_one()

    @db_operation("get_workflow_runs_for_organization_by_status")
    async def get_workflow_runs_for_organization_by_status(
        self,
        organization_id: str,
        status: WorkflowRunStatus,
        limit: int | None = None,
    ) -> list[WorkflowRun]:
        """Return workflow runs for an organization ordered oldest-first."""
        async with self.Session() as session:
            query = (
                select(WorkflowRunModel)
                .filter(WorkflowRunModel.organization_id == organization_id)
                .filter(WorkflowRunModel.status == status.value)
                .order_by(WorkflowRunModel.created_at.asc())
            )
            if limit is not None:
                query = query.limit(limit)
            workflow_runs = (await session.scalars(query)).all()
            return [convert_to_workflow_run(workflow_run) for workflow_run in workflow_runs]

    @db_operation("get_workflow_runs_for_organization_by_statuses")
    async def get_workflow_runs_for_organization_by_statuses(
        self,
        organization_id: str,
        statuses: list[WorkflowRunStatus],
        limit: int | None = None,
    ) -> list[WorkflowRun]:
        """Return workflow runs for an organization filtered by multiple statuses."""
        if not statuses:
            return []

        async with self.Session() as session:
            query = (
                select(WorkflowRunModel)
                .filter(WorkflowRunModel.organization_id == organization_id)
                .filter(WorkflowRunModel.status.in_([status.value for status in statuses]))
                .order_by(WorkflowRunModel.created_at.asc())
            )
            if limit is not None:
                query = query.limit(limit)
            workflow_runs = (await session.scalars(query)).all()
            return [convert_to_workflow_run(workflow_run) for workflow_run in workflow_runs]

    async def _workflow_runs_for_workflow_permanent_id_query(
        self,
        workflow_permanent_id: str,
        organization_id: str,
        *,
        status: list[WorkflowRunStatus] | None,
        search_key: str | None,
        error_code: str | None,
        exclude_child_runs: bool,
        created_at_start: datetime | None,
        created_at_end: datetime | None,
        run_tags: Sequence[tuple[str | None, str | None]] | None,
        project_status_for_reads: bool,
        include_ember_runs: bool,
        workflow_run_ids: Sequence[str] | None,
        failure_categories: Sequence[str] | None = None,
        min_duration_ms: int | None = None,
        max_duration_ms: int | None = None,
        trigger_types: Sequence[str] | None = None,
    ) -> Select[tuple[WorkflowRunModel, str]]:
        """The filtered, unordered and unpaged runs list, shared by the page and its count."""
        query = (
            select(WorkflowRunModel, WorkflowModel.title)
            .join(WorkflowModel, WorkflowModel.workflow_id == WorkflowRunModel.workflow_id)
            .filter(WorkflowRunModel.workflow_permanent_id == workflow_permanent_id)
            .filter(WorkflowRunModel.organization_id == organization_id)
        )
        if not include_ember_runs:
            query = query.filter(WorkflowRunModel.ember_session_id.is_(None))
        folder_access_filter = await _folder_access_filter(organization_id, WorkflowRunModel.workflow_permanent_id)
        if folder_access_filter is not None:
            query = query.filter(folder_access_filter)
        if exclude_child_runs:
            query = query.filter(WorkflowRunModel.parent_workflow_run_id.is_(None))
        if workflow_run_ids is not None:
            query = query.filter(WorkflowRunModel.workflow_run_id.in_(workflow_run_ids))
        query = self._apply_workflow_run_search_key_filter(query, search_key)
        query = self._apply_error_code_filter(query, error_code, organization_id)
        if status:
            query = query.filter(
                workflow_run_status_for_reads_filter(status)
                if project_status_for_reads
                else WorkflowRunModel.status.in_(status)
            )
        if created_at_start is not None:
            query = query.filter(WorkflowRunModel.created_at >= created_at_start)
        if created_at_end is not None:
            query = query.filter(WorkflowRunModel.created_at < created_at_end)
        for subquery in run_tag_run_id_subqueries(run_tags, organization_id):
            query = query.filter(WorkflowRunModel.workflow_run_id.in_(subquery))
        if failure_categories:
            query = query.filter(self._primary_failure_category_filter(failure_categories))
        if min_duration_ms is not None or max_duration_ms is not None:
            duration_ms = self._run_duration_ms_expr()
            query = query.filter(WorkflowRunModel.finished_at.is_not(None))
            if min_duration_ms is not None:
                query = query.filter(duration_ms >= min_duration_ms)
            if max_duration_ms is not None:
                query = query.filter(duration_ms <= max_duration_ms)
        if trigger_types:
            query = query.filter(WorkflowRunModel.trigger_type.in_(trigger_types))
        return query

    def _primary_failure_category_filter(
        self, categories: Sequence[str], status: ColumnElement[str] | None = None
    ) -> ColumnElement[bool]:
        """Match the primary failure category, the first entry of failure_category, as the run badge shows it.

        A first entry that is a diagnostic or bookkeeping label never matches, nor does a run that is not a failure.
        """
        if self._dialect_name == "sqlite":
            category = func.json_extract(WorkflowRunModel.failure_category, "$[0].category")
            reason_code = func.json_extract(WorkflowRunModel.failure_category, "$[0].reason_code")
        else:
            primary = cast(WorkflowRunModel.failure_category, JSONB)[0]
            category = primary["category"].astext
            reason_code = primary["reason_code"].astext
        return and_(
            (WorkflowRunModel.status if status is None else status).in_(_PRIMARY_FAILURE_CATEGORY_STATUSES),
            category.in_(categories),
            or_(reason_code.is_(None), reason_code.not_in(_NON_PRIMARY_FAILURE_REASON_CODES)),
        )

    def _run_duration_ms_expr(self) -> ColumnElement[Any]:
        """The duration the run list shows: finished_at minus started_at, or created_at for a run never started."""
        start = func.coalesce(WorkflowRunModel.started_at, WorkflowRunModel.created_at)
        if self._dialect_name == "sqlite":
            return func.round((func.julianday(WorkflowRunModel.finished_at) - func.julianday(start)) * 86_400_000)
        return func.extract("epoch", WorkflowRunModel.finished_at - start) * 1000

    @db_operation("get_workflow_runs_for_workflow_permanent_id", expected_errors=(RunsListSearchCanceled,))
    async def get_workflow_runs_for_workflow_permanent_id(
        self,
        workflow_permanent_id: str,
        organization_id: str,
        page: int = 1,
        page_size: int = 10,
        status: list[WorkflowRunStatus] | None = None,
        search_key: str | None = None,
        error_code: str | None = None,
        exclude_child_runs: bool = False,
        created_at_start: datetime | None = None,
        created_at_end: datetime | None = None,
        run_tags: Sequence[tuple[str | None, str | None]] | None = None,
        project_status_for_reads: bool = False,
        include_ember_runs: bool = False,
        workflow_run_ids: Sequence[str] | None = None,
        failure_categories: Sequence[str] | None = None,
        min_duration_ms: int | None = None,
        max_duration_ms: int | None = None,
        trigger_types: Sequence[str] | None = None,
    ) -> list[WorkflowRun]:
        """
        Get runs for a workflow, optionally searching its title, run ID, inputs, webhook URL,
        and complete browser, credential, run or task identifiers.
        """
        await _hidden_workflow_ids(organization_id)  # before checking out a connection
        heap_filters = (
            bool(failure_categories)
            or min_duration_ms is not None
            or max_duration_ms is not None
            or bool(trigger_types)
        )
        async with self.Session() as session:
            statement_timeout_seconds: float | None = None
            if _is_bounded_runs_list_read(session, search_key, heap_filters=heap_filters):
                # Start after checkout so pool wait does not consume the connection-hold budget.
                await session.connection()
                statement_timeout_seconds = RUNS_LIST_STATEMENT_TIMEOUT_SECONDS
                await apply_statement_timeout(session, statement_timeout_seconds)
            db_page = page - 1  # offset logic is 0 based
            query = await self._workflow_runs_for_workflow_permanent_id_query(
                workflow_permanent_id,
                organization_id,
                status=status,
                search_key=search_key,
                error_code=error_code,
                exclude_child_runs=exclude_child_runs,
                created_at_start=created_at_start,
                created_at_end=created_at_end,
                run_tags=run_tags,
                project_status_for_reads=project_status_for_reads,
                include_ember_runs=include_ember_runs,
                workflow_run_ids=workflow_run_ids,
                failure_categories=failure_categories,
                min_duration_ms=min_duration_ms,
                max_duration_ms=max_duration_ms,
                trigger_types=trigger_types,
            )
            query = query.order_by(WorkflowRunModel.created_at.desc()).limit(page_size).offset(db_page * page_size)
            try:
                workflow_runs_and_titles_tuples = (await session.execute(query)).all()
            except StatementError as exc:
                if not (search_key or heap_filters) or not is_statement_timeout(exc):
                    raise
                # Typed for the route to report, and only for this statement: a cancellation in any
                # other query of the request is not the search's and keeps its own error and log.
                exc.hide_parameters = True
                raise RunsListSearchCanceled(
                    # A filter's timeout is the caller's to narrow, even beside an exact identifier search.
                    indexed_search=not heap_filters and is_indexed_runs_list_search_key(search_key or ""),
                    statement_timeout_seconds=statement_timeout_seconds,
                ) from exc
            workflow_runs = [
                convert_to_workflow_run(run, workflow_title=title, debug_enabled=self.debug_enabled)
                for run, title in workflow_runs_and_titles_tuples
            ]
            return workflow_runs

    @db_operation("count_workflow_runs_for_workflow_permanent_id", log_errors=False)
    async def count_workflow_runs_for_workflow_permanent_id(
        self,
        workflow_permanent_id: str,
        organization_id: str,
        status: list[WorkflowRunStatus] | None = None,
        search_key: str | None = None,
        error_code: str | None = None,
        exclude_child_runs: bool = False,
        created_at_start: datetime | None = None,
        created_at_end: datetime | None = None,
        run_tags: Sequence[tuple[str | None, str | None]] | None = None,
        project_status_for_reads: bool = False,
        include_ember_runs: bool = False,
        workflow_run_ids: Sequence[str] | None = None,
        failure_categories: Sequence[str] | None = None,
        min_duration_ms: int | None = None,
        max_duration_ms: int | None = None,
        trigger_types: Sequence[str] | None = None,
    ) -> ListTotal:
        cap = _list_total_cap(search_key)
        await _hidden_workflow_ids(organization_id)  # before checking out a connection
        async with self.Session() as session:
            await start_list_total_budget(session)
            query = await self._workflow_runs_for_workflow_permanent_id_query(
                workflow_permanent_id,
                organization_id,
                status=status,
                search_key=search_key,
                error_code=error_code,
                exclude_child_runs=exclude_child_runs,
                created_at_start=created_at_start,
                created_at_end=created_at_end,
                run_tags=run_tags,
                project_status_for_reads=project_status_for_reads,
                include_ember_runs=include_ember_runs,
                workflow_run_ids=workflow_run_ids,
                failure_categories=failure_categories,
                min_duration_ms=min_duration_ms,
                max_duration_ms=max_duration_ms,
                trigger_types=trigger_types,
            )
            counted = await count_up_to(session, query.with_only_columns(WorkflowRunModel.workflow_run_id), cap)
        return ListTotal.from_counted(counted, cap)

    @db_operation("get_workflow_runs_for_browser_session")
    async def get_workflow_runs_for_browser_session(
        self,
        browser_session_id: str,
        organization_id: str,
        page: int = 1,
        page_size: int = 10,
    ) -> list[WorkflowRun]:
        await _hidden_workflow_ids(organization_id)  # before checking out a connection
        async with self.Session() as session:
            db_page = page - 1
            query = (
                select(WorkflowRunModel, WorkflowModel.title)
                .join(WorkflowModel, WorkflowModel.workflow_id == WorkflowRunModel.workflow_id)
                .filter(WorkflowRunModel.browser_session_id == browser_session_id)
                .filter(WorkflowRunModel.organization_id == organization_id)
                .filter(WorkflowRunModel.parent_workflow_run_id.is_(None))
                .filter(WorkflowRunModel.ember_session_id.is_(None))
            )
            folder_access_filter = await _folder_access_filter(organization_id, WorkflowRunModel.workflow_permanent_id)
            if folder_access_filter is not None:
                query = query.where(folder_access_filter)
            query = query.order_by(WorkflowRunModel.created_at.desc()).limit(page_size).offset(db_page * page_size)
            workflow_runs_and_titles_tuples = (await session.execute(query)).all()
            return [
                convert_to_workflow_run(run, workflow_title=title, debug_enabled=self.debug_enabled)
                for run, title in workflow_runs_and_titles_tuples
            ]

    @db_operation("get_workflow_run_ids_by_browser_session_ids")
    async def get_workflow_run_ids_by_browser_session_ids(
        self, browser_session_ids: Collection[str], organization_id: str
    ) -> dict[str, set[str]]:
        """Return every run associated with each session, without applying caller visibility filters."""
        if not browser_session_ids:
            return {}

        associations = union_all(
            select(WorkflowRunModel.browser_session_id, WorkflowRunModel.workflow_run_id).where(
                WorkflowRunModel.organization_id == organization_id,
                WorkflowRunModel.browser_session_id.in_(browser_session_ids),
            ),
            select(TaskModel.browser_session_id, TaskModel.workflow_run_id).where(
                TaskModel.organization_id == organization_id,
                TaskModel.browser_session_id.in_(browser_session_ids),
                TaskModel.workflow_run_id.is_not(None),
            ),
            select(TaskV2Model.browser_session_id, TaskV2Model.workflow_run_id).where(
                TaskV2Model.organization_id == organization_id,
                TaskV2Model.browser_session_id.in_(browser_session_ids),
                TaskV2Model.workflow_run_id.is_not(None),
            ),
            select(WorkflowRunAttemptModel.pinned_browser_session_id, WorkflowRunAttemptModel.workflow_run_id).where(
                WorkflowRunAttemptModel.organization_id == organization_id,
                WorkflowRunAttemptModel.pinned_browser_session_id.in_(browser_session_ids),
            ),
            select(
                PersistentBrowserSessionModel.persistent_browser_session_id,
                PersistentBrowserSessionModel.created_for_workflow_run_id,
            ).where(
                PersistentBrowserSessionModel.organization_id == organization_id,
                PersistentBrowserSessionModel.persistent_browser_session_id.in_(browser_session_ids),
                PersistentBrowserSessionModel.created_for_workflow_run_id.is_not(None),
            ),
        )
        association_roots = associations.subquery()
        session_runs = (
            select(
                association_roots.c.browser_session_id,
                association_roots.c.workflow_run_id,
                WorkflowRunModel.browser_address,
            )
            .outerjoin(WorkflowRunModel, WorkflowRunModel.workflow_run_id == association_roots.c.workflow_run_id)
            .cte("session_workflow_runs", recursive=True)
        )
        session_runs = session_runs.union(
            select(
                session_runs.c.browser_session_id,
                WorkflowRunModel.workflow_run_id,
                WorkflowRunModel.browser_address,
            )
            .join(WorkflowRunModel, WorkflowRunModel.parent_workflow_run_id == session_runs.c.workflow_run_id)
            .where(
                WorkflowRunModel.organization_id == organization_id,
                WorkflowRunModel.browser_session_id.is_(None),
                session_runs.c.browser_address.is_not(None),
                WorkflowRunModel.browser_address == session_runs.c.browser_address,
            )
        )
        async with self.Session() as session:
            rows = (
                await session.execute(select(session_runs.c.browser_session_id, session_runs.c.workflow_run_id))
            ).all()

        runs_by_session: dict[str, set[str]] = {}
        for browser_session_id, workflow_run_id in rows:
            if browser_session_id and workflow_run_id:
                runs_by_session.setdefault(browser_session_id, set()).add(workflow_run_id)
        return runs_by_session

    @db_operation("get_workflow_metadata_for_browser_session")
    async def get_workflow_metadata_for_browser_session(
        self, browser_session_id: str, organization_id: str
    ) -> list[dict[str, Any]]:
        identifiers = self._indexed_identifier_run_ids(browser_session_id, standalone_tasks=False)
        if identifiers is None:
            raise ValueError("invalid_browser_session_identifier")
        pinned_runs = select(WorkflowRunAttemptModel.workflow_run_id).where(
            WorkflowRunAttemptModel.organization_id == organization_id,
            WorkflowRunAttemptModel.pinned_browser_session_id == browser_session_id,
        )
        await _hidden_workflow_ids(organization_id)  # before checking out a connection
        async with self.Session() as session:
            query = (
                select(
                    WorkflowRunModel.workflow_run_id,
                    WorkflowRunModel.organization_id,
                    WorkflowRunModel.browser_session_id,
                    WorkflowRunModel.workflow_permanent_id,
                    WorkflowRunModel.ember_session_id.label("copilot_session_id"),
                    WorkflowRunModel.status,
                    WorkflowRunModel.created_at,
                    WorkflowRunModel.finished_at,
                    WorkflowRunModel.credits_used,
                    WorkflowRunModel.cached_credits_used,
                )
                .where(WorkflowRunModel.organization_id == organization_id)
                .where(
                    or_(
                        WorkflowRunModel.workflow_run_id.in_(identifiers),
                        WorkflowRunModel.workflow_run_id.in_(pinned_runs),
                    )
                )
                .order_by(WorkflowRunModel.created_at.desc(), WorkflowRunModel.workflow_run_id.desc())
            )
            folder_access_filter = await _folder_access_filter(organization_id, WorkflowRunModel.workflow_permanent_id)
            if folder_access_filter is not None:
                query = query.where(folder_access_filter)
            query = query.limit(101)
            result = await session.execute(query)
            return [
                {**dict(row), "association_browser_session_id": browser_session_id} for row in result.mappings().all()
            ]

    @db_operation("get_workflow_runs_by_parent_workflow_run_id")
    async def get_workflow_runs_by_parent_workflow_run_id(
        self,
        parent_workflow_run_id: str,
        organization_id: str | None = None,
    ) -> list[WorkflowRun]:
        async with self.Session() as session:
            query = select(WorkflowRunModel).filter(WorkflowRunModel.parent_workflow_run_id == parent_workflow_run_id)
            if organization_id is not None:
                query = query.filter(WorkflowRunModel.organization_id == organization_id)
            workflow_runs = (await session.scalars(query)).all()
            return [convert_to_workflow_run(run) for run in workflow_runs]

    @db_operation("get_small_workflow_run_output_parameters")
    async def get_small_workflow_run_output_parameters(
        self, workflow_run_id: str, max_text_length: int
    ) -> list[WorkflowRunOutputParameter] | None:
        async with self.Session() as session:
            model = WorkflowRunOutputParameterModel
            length: ColumnElement[int] = func.length(cast(model.value, Text))
            if session.bind.dialect.name == "postgresql":
                length = case((func.pg_column_size(model.value) > max_text_length, max_text_length + 1), else_=length)
            total = (
                select(func.coalesce(func.sum(length), 0).label("size"))
                .where(model.workflow_run_id == workflow_run_id)
                .subquery()
            )
            query = (
                select(total.c.size, model)
                .select_from(total)
                .outerjoin(model, and_(model.workflow_run_id == workflow_run_id, total.c.size <= max_text_length))
                .order_by(model.created_at)
            )
            rows = (await session.execute(query)).all()
            if rows[0][0] > max_text_length:
                return None
            return [
                convert_to_workflow_run_output_parameter(parameter, self.debug_enabled)
                for _, parameter in rows
                if parameter is not None
            ]

    @db_operation("stream_workflow_run_output_texts", expected_errors=(OSError,))
    async def stream_workflow_run_output_texts(
        self, workflow_run_id: str, receive: Callable[[str, datetime, str | None], Awaitable[None]]
    ) -> None:
        async with self.Session() as session:
            model = WorkflowRunOutputParameterModel
            try:
                # Sort stored JSON so PostgreSQL can carry TOAST pointers until the text cast.
                ordered_outputs = (
                    select(model.output_parameter_id, model.created_at, model.value)
                    .where(model.workflow_run_id == workflow_run_id)
                    .order_by(model.created_at)
                    .subquery()
                )
                rows = await session.stream(
                    select(
                        ordered_outputs.c.output_parameter_id,
                        ordered_outputs.c.created_at,
                        cast(ordered_outputs.c.value, Text),
                    )
                    .order_by(ordered_outputs.c.created_at)
                    .execution_options(yield_per=1)
                )
                async for output_parameter_id, created_at, text in rows:
                    await receive(output_parameter_id, created_at, text)
                    del text
            finally:
                if session.bind.dialect.name == "postgresql":
                    # A pooled Postgres connection keeps a receive buffer as large as its largest row.
                    await session.invalidate()

    @db_operation("get_workflow_run_outputs_holding")
    async def get_workflow_run_outputs_holding(
        self, workflow_run_id: str, text: str, known_versions: Collection[str]
    ) -> dict[str, Any]:
        """The outputs written since ``known_versions``, by version: the value if its JSON holds ``text``, else None.
        The database looks for the text, so a large value without it is never loaded here."""
        async with self.Session() as session:
            model = WorkflowRunOutputParameterModel
            version: ColumnElement[str] = model.output_parameter_id
            wanted: ColumnElement[bool] = model.workflow_run_id == workflow_run_id
            if session.bind.dialect.name == "postgresql":
                # Each write gives a row a new xmin. SQLite has no such mark, so there every output is read each time.
                version = version + ":" + cast(literal_column("xmin"), Text)
                wanted = and_(wanted, version.not_in(known_versions))
            value = case((cast(model.value, Text).contains(text, autoescape=True), model.value))
            return dict((await session.execute(select(version, value).where(wanted))).tuples().all())

    @db_operation("get_workflow_run_output_parameters")
    async def get_workflow_run_output_parameters(
        self, workflow_run_id: str, prefer_capped: bool = False
    ) -> list[WorkflowRunOutputParameter]:
        async with self.Session() as session:
            if prefer_capped:
                table = WorkflowRunOutputParameterModel.__table__
                capped = (
                    select(*prefer_capped_columns(table, raw="value", capped="capped_value"))
                    .where(table.c.workflow_run_id == workflow_run_id)
                    .subquery()
                )
                # adapt_on_names: the replaced column is a COALESCE expression, not something
                # derived from `value`, so the mapper can only match it by name. Without this
                # the attribute reads as expired and each row lazy-loads the whole value.
                capped_parameter = aliased(WorkflowRunOutputParameterModel, capped, adapt_on_names=True)
                query = (
                    select(capped_parameter)
                    .options(undefer(capped_parameter.capped_extracted_information))
                    .order_by(capped_parameter.created_at)
                )
            else:
                query = (
                    select(WorkflowRunOutputParameterModel)
                    .filter_by(workflow_run_id=workflow_run_id)
                    .order_by(WorkflowRunOutputParameterModel.created_at)
                )
            workflow_run_output_parameters = (await session.scalars(query)).all()
            return [
                convert_to_workflow_run_output_parameter(parameter, self.debug_enabled)
                for parameter in workflow_run_output_parameters
            ]

    @db_operation("get_workflow_run_output_parameter_by_id")
    async def get_workflow_run_output_parameter_by_id(
        self, workflow_run_id: str, output_parameter_id: str
    ) -> WorkflowRunOutputParameter | None:
        async with self.Session() as session:
            parameter = (
                await session.scalars(
                    select(WorkflowRunOutputParameterModel)
                    .filter_by(workflow_run_id=workflow_run_id)
                    .filter_by(output_parameter_id=output_parameter_id)
                    .order_by(WorkflowRunOutputParameterModel.created_at)
                )
            ).first()

            if parameter:
                return convert_to_workflow_run_output_parameter(parameter, self.debug_enabled)

            return None

    @db_operation("create_or_update_workflow_run_output_parameter")
    async def create_or_update_workflow_run_output_parameter(
        self,
        workflow_run_id: str,
        output_parameter_id: str,
        value: dict[str, Any] | list | str | None,
    ) -> WorkflowRunOutputParameter:
        write = capped_jsonb_write(
            value,
            context={"workflow_run_id": workflow_run_id, "output_parameter_id": output_parameter_id},
            with_extracted_information=True,
        )
        async with self.Session() as session:
            # check if the workflow run output parameter already exists
            # if it does, update the value
            if workflow_run_output_parameter := (
                await session.scalars(
                    select(WorkflowRunOutputParameterModel)
                    .filter_by(workflow_run_id=workflow_run_id)
                    .filter_by(output_parameter_id=output_parameter_id)
                )
            ).first():
                LOG.info(
                    "Updating existing workflow run output parameter",
                    workflow_run_id=workflow_run_output_parameter.workflow_run_id,
                    output_parameter_id=workflow_run_output_parameter.output_parameter_id,
                )
                workflow_run_output_parameter.value = write.value
                workflow_run_output_parameter.capped_value = write.capped_value
                workflow_run_output_parameter.capped_extracted_information = write.extracted_information
                await session.flush()
                result = convert_to_workflow_run_output_parameter(workflow_run_output_parameter, self.debug_enabled)
                await session.commit()
                return result

            # if it does not exist, create a new one
            workflow_run_output_parameter = WorkflowRunOutputParameterModel(
                workflow_run_id=workflow_run_id,
                output_parameter_id=output_parameter_id,
                value=write.value,
                capped_value=write.capped_value,
                capped_extracted_information=write.extracted_information,
            )
            session.add(workflow_run_output_parameter)
            await session.flush()
            result = convert_to_workflow_run_output_parameter(workflow_run_output_parameter, self.debug_enabled)
            await session.commit()
            return result

    @db_operation("update_workflow_run_output_parameter")
    async def update_workflow_run_output_parameter(
        self,
        workflow_run_id: str,
        output_parameter_id: str,
        value: dict[str, Any] | list | str | None,
    ) -> WorkflowRunOutputParameter:
        write = capped_jsonb_write(
            value,
            context={"workflow_run_id": workflow_run_id, "output_parameter_id": output_parameter_id},
            with_extracted_information=True,
        )
        async with self.Session() as session:
            workflow_run_output_parameter = (
                await session.scalars(
                    select(WorkflowRunOutputParameterModel)
                    .filter_by(workflow_run_id=workflow_run_id)
                    .filter_by(output_parameter_id=output_parameter_id)
                )
            ).first()
            if not workflow_run_output_parameter:
                raise NotFoundError(
                    f"WorkflowRunOutputParameter not found for {workflow_run_id} and {output_parameter_id}"
                )
            workflow_run_output_parameter.value = write.value
            workflow_run_output_parameter.capped_value = write.capped_value
            workflow_run_output_parameter.capped_extracted_information = write.extracted_information
            await session.flush()
            result = convert_to_workflow_run_output_parameter(workflow_run_output_parameter, self.debug_enabled)
            await session.commit()
            return result

    @db_operation("create_workflow_run_parameter")
    async def create_workflow_run_parameter(
        self, workflow_run_id: str, workflow_parameter: WorkflowParameter, value: Any
    ) -> WorkflowRunParameter:
        workflow_parameter_id = workflow_parameter.workflow_parameter_id
        async with self.Session() as session:
            workflow_run_parameter = WorkflowRunParameterModel(
                workflow_run_id=workflow_run_id,
                workflow_parameter_id=workflow_parameter_id,
                value=value,
            )
            session.add(workflow_run_parameter)
            await session.flush()
            converted = convert_to_workflow_run_parameter(
                workflow_run_parameter, workflow_parameter, self.debug_enabled
            )
            await session.commit()
            return converted

    @db_operation("create_workflow_run_parameters", expected_errors=(InvalidWorkflowParameter,))
    async def create_workflow_run_parameters(
        self,
        workflow_run_id: str,
        workflow_parameter_values: list[tuple[WorkflowParameter, Any]],
    ) -> list[WorkflowRunParameter]:
        """The created parameters as get_workflow_run_parameters returns them, converted from the stored text, so a
        stored value that a read cannot convert raises InvalidWorkflowParameter here too, after the commit."""
        if not workflow_parameter_values:
            return []

        created_at = naive_utc_now()
        rows = [
            {
                "workflow_run_id": workflow_run_id,
                "workflow_parameter_id": workflow_parameter.workflow_parameter_id,
                "value": value,
                "created_at": created_at,
            }
            for workflow_parameter, value in workflow_parameter_values
        ]

        async with self.Session() as session:
            # One multi-VALUES statement. An ORM add_all + flush has no RETURNING here, so on psycopg it
            # becomes a pipelined executemany that waits on the event loop once per row.
            stored = await session.execute(
                insert(WorkflowRunParameterModel)
                .values(rows)
                .returning(WorkflowRunParameterModel.workflow_parameter_id, WorkflowRunParameterModel.value)
            )
            stored_values = dict(stored.tuples().all())
            await session.commit()
        # The value column is text and the driver renders a bool or number into it, so only the stored text converts
        # as a read of it does.
        return [
            convert_to_workflow_run_parameter(
                WorkflowRunParameterModel(**{**row, "value": stored_values[row["workflow_parameter_id"]]}),
                workflow_parameter,
                self.debug_enabled,
            )
            for row, (workflow_parameter, _) in zip(rows, workflow_parameter_values, strict=True)
        ]

    @db_operation("get_workflow_run_parameters")
    async def get_workflow_run_parameters(
        self, workflow_run_id: str
    ) -> list[tuple[WorkflowParameter, WorkflowRunParameter]]:
        async with self.Session() as session:
            workflow_run_parameters = (
                await session.scalars(select(WorkflowRunParameterModel).filter_by(workflow_run_id=workflow_run_id))
            ).all()
            if not workflow_run_parameters:
                return []
            if self._workflow_parameter_reader is None:
                raise RuntimeError("workflow_parameter_reader dependency not set")
            workflow_parameters_by_id = {
                workflow_parameter.workflow_parameter_id: workflow_parameter
                for workflow_parameter in await self._workflow_parameter_reader.get_workflow_parameters_by_ids(
                    [workflow_run_parameter.workflow_parameter_id for workflow_run_parameter in workflow_run_parameters]
                )
            }
            results = []
            for workflow_run_parameter in workflow_run_parameters:
                workflow_parameter = workflow_parameters_by_id.get(workflow_run_parameter.workflow_parameter_id)
                if not workflow_parameter:
                    raise WorkflowParameterNotFound(workflow_parameter_id=workflow_run_parameter.workflow_parameter_id)
                results.append(
                    (
                        workflow_parameter,
                        convert_to_workflow_run_parameter(
                            workflow_run_parameter,
                            workflow_parameter,
                            self.debug_enabled,
                        ),
                    )
                )
            return results

    @db_operation("has_marked_input_above")
    async def has_marked_input_above(self, workflow_run_id: str, organization_id: str) -> bool:
        """Whether an agent above this run has an input marked redacted or secret. A marked input that was removed
        after its agent ran counts, and so does a run above that is not found."""
        columns = (
            WorkflowRunModel.workflow_run_id,
            WorkflowRunModel.workflow_id,
            WorkflowRunModel.parent_workflow_run_id,
            WorkflowRunModel.created_at,
        )
        runs = (
            select(*columns)
            .where(
                WorkflowRunModel.workflow_run_id == workflow_run_id,
                WorkflowRunModel.organization_id == organization_id,
            )
            .cte("run_and_runs_above", recursive=True)
        )
        runs = runs.union(
            select(*columns)
            .join(runs, WorkflowRunModel.workflow_run_id == runs.c.parent_workflow_run_id)
            .where(WorkflowRunModel.organization_id == organization_id)
        )
        marked = exists().where(
            WorkflowParameterModel.workflow_id == runs.c.workflow_id,
            WorkflowParameterModel.sensitivity != WorkflowParameterSensitivity.PERMISSIVE.value,
            or_(WorkflowParameterModel.deleted_at.is_(None), WorkflowParameterModel.deleted_at > runs.c.created_at),
            runs.c.workflow_run_id != workflow_run_id,
        )
        first_run_found = exists().where(runs.c.parent_workflow_run_id.is_(None))
        async with self.Session() as session:
            return bool(await session.scalar(select(or_(marked, ~first_run_found))))

    @db_operation("get_artifacts_for_attempt")
    async def get_artifacts_for_attempt(
        self,
        workflow_run_id: str,
        organization_id: str,
        attempt_number: int,
        started_at: datetime | None,
        successor_started_at: datetime | None,
        *,
        artifact_run_id: str | None = None,
    ) -> list[Artifact]:
        artifact_run_id = artifact_run_id or workflow_run_id
        descendants = select(
            cast(literal(workflow_run_id), Text).label("workflow_run_id"),
            cast(literal(None), Integer).label("attempt_number"),
        ).cte("attempt_descendants", recursive=True)
        child = WorkflowRunModel.__table__.alias("attempt_child")
        spawning_block = WorkflowRunBlockModel.__table__.alias("attempt_spawning_block")
        child_attempt = case(
            (
                descendants.c.workflow_run_id == workflow_run_id,
                func.coalesce(spawning_block.c.attempt_number, 1),
            ),
            else_=descendants.c.attempt_number,
        ).label("attempt_number")
        parent_link = child.c.parent_workflow_run_id == descendants.c.workflow_run_id
        block_link = and_(
            spawning_block.c.organization_id == organization_id,
            spawning_block.c.workflow_run_id == descendants.c.workflow_run_id,
        )
        parent_source = child
        block_source = spawning_block
        if self._dialect_name == "sqlite":
            parent_source = _AncestryJoin(descendants, child, parent_link)
            block_source = _AncestryJoin(descendants, spawning_block, block_link)
        parent_children = (
            select(child.c.workflow_run_id, descendants.c.attempt_number)
            .select_from(parent_source)
            .where(parent_link, child.c.organization_id == organization_id, child.c.workflow_run_id != workflow_run_id)
            .correlate(descendants)
        )
        block_children = (
            select(child.c.workflow_run_id, child_attempt)
            .select_from(block_source.join(child, child.c.workflow_run_id == spawning_block.c.block_workflow_run_id))
            .where(block_link, child.c.organization_id == organization_id, child.c.workflow_run_id != workflow_run_id)
            .correlate(descendants)
        )
        if self._dialect_name == "sqlite":
            descendants = descendants.union(parent_children, block_children)
        else:
            # PostgreSQL permits one recursive reference; LATERAL keeps both indexed branches correlated to it.
            children = parent_children.union_all(block_children).lateral("attempt_children")
            descendants = descendants.union(
                select(children.c.workflow_run_id, children.c.attempt_number).select_from(
                    descendants.join(children, true())
                )
            )

        def relative_attempt(owner: Any, counter: Any) -> Any:
            return case(
                (owner == workflow_run_id, func.coalesce(counter, 1)),
                else_=select(func.max(descendants.c.attempt_number))
                .where(descendants.c.workflow_run_id == owner)
                .correlate_except(descendants)
                .scalar_subquery(),
            )

        task_attempt = (
            select(relative_attempt(TaskModel.workflow_run_id, TaskModel.attempt_number))
            .where(TaskModel.task_id == ArtifactModel.task_id)
            .scalar_subquery()
        )
        step_attempt = (
            select(relative_attempt(TaskModel.workflow_run_id, TaskModel.attempt_number))
            .join(StepModel, StepModel.task_id == TaskModel.task_id)
            .where(StepModel.step_id == ArtifactModel.step_id)
            .scalar_subquery()
        )
        block_attempt = (
            select(relative_attempt(WorkflowRunBlockModel.workflow_run_id, WorkflowRunBlockModel.attempt_number))
            .where(WorkflowRunBlockModel.workflow_run_block_id == ArtifactModel.workflow_run_block_id)
            .scalar_subquery()
        )
        attributed_attempt = case(
            (ArtifactModel.task_id.isnot(None), task_attempt),
            (ArtifactModel.step_id.isnot(None), step_attempt),
            (ArtifactModel.workflow_run_block_id.isnot(None), block_attempt),
            else_=None,
        )
        window = [attributed_attempt.is_(None)]
        if started_at is not None:
            window.append(ArtifactModel.created_at >= to_naive_utc(started_at))
        if successor_started_at is not None:
            window.append(ArtifactModel.created_at < to_naive_utc(successor_started_at))
        async with self.Session() as session:
            rows = (
                await session.scalars(
                    select(ArtifactModel)
                    .where(
                        or_(ArtifactModel.run_id == artifact_run_id, ArtifactModel.workflow_run_id == artifact_run_id),
                        ArtifactModel.organization_id == organization_id,
                        ArtifactModel.artifact_type.in_(
                            [
                                ArtifactType.DOWNLOAD,
                                ArtifactType.RECORDING,
                                ArtifactType.SCREENSHOT_ACTION,
                                ArtifactType.SCREENSHOT_FINAL,
                            ]
                        ),
                        or_(attributed_attempt == attempt_number, and_(*window)),
                    )
                    .order_by(ArtifactModel.created_at)
                )
            ).all()
            return [convert_to_artifact(row, self.debug_enabled) for row in rows]

    @db_operation("get_workflow_run_block_errors")
    async def get_workflow_run_block_errors(
        self,
        workflow_run_id: str,
        organization_id: str | None = None,
        attempt_number: int | None = None,
        *,
        only_error_output: bool = False,
    ) -> list[WorkflowRunBlockErrorRow]:
        """Return block provenance and error details for errored blocks in stable creation order."""
        output = (
            case(
                (
                    WorkflowRunBlockModel.block_type.in_(
                        (BlockType.CODE.value, BlockType.WEB_SEARCH.value, BlockType.AGENT_STEP.value)
                    ),
                    WorkflowRunBlockModel.output,
                ),
            ).label("output")
            if only_error_output
            else WorkflowRunBlockModel.output
        )
        async with self.Session() as session:
            query = select(
                WorkflowRunBlockModel.workflow_run_block_id,
                WorkflowRunBlockModel.error_codes,
                WorkflowRunBlockModel.failure_reason,
                output,
                WorkflowRunBlockModel.block_type,
                WorkflowRunBlockModel.label,
                WorkflowRunBlockModel.current_index,
                WorkflowRunBlockModel.final_url,
            ).filter_by(workflow_run_id=workflow_run_id)
            if organization_id is not None:
                query = query.filter_by(organization_id=organization_id)
            if attempt_number is not None:
                attempt_filter = WorkflowRunBlockModel.attempt_number == attempt_number
                if attempt_number == 1:
                    # Blocks written before attempt tracking carry no attempt number.
                    attempt_filter = or_(attempt_filter, WorkflowRunBlockModel.attempt_number.is_(None))
                query = query.where(attempt_filter)
            query = query.where(WorkflowRunBlockModel.error_codes.isnot(None))
            query = query.order_by(WorkflowRunBlockModel.created_at, WorkflowRunBlockModel.workflow_run_block_id)
            rows = (await session.execute(query)).all()
            return [
                WorkflowRunBlockErrorRow(
                    row.workflow_run_block_id,
                    row.error_codes,
                    row.failure_reason,
                    row.output,
                    row.block_type,
                    row.label,
                    row.current_index,
                    row.final_url,
                )
                for row in rows
            ]

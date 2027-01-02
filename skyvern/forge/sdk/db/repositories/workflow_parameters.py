from __future__ import annotations

import json
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Mapping
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Literal

import structlog
from sqlalchemy import cast, func, or_, select, text
from sqlalchemy.dialects.postgresql import JSONB, JSONPATH
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from sqlalchemy.orm import defer, load_only

from skyvern.config import settings
from skyvern.forge.sdk.core.skyvern_context import redact_new_account_passwords_as_note
from skyvern.forge.sdk.db._error_handling import db_operation
from skyvern.forge.sdk.db._sentinels import _UNSET, _Unset
from skyvern.forge.sdk.db.base_alchemy_db import _SessionFactory, read_with_disconnect_recovery
from skyvern.forge.sdk.db.base_repository import BaseRepository
from skyvern.forge.sdk.db.datetime_utils import naive_utc_now, to_naive_utc
from skyvern.forge.sdk.db.exceptions import (
    DatabaseConnectionUnavailableError,
    DuplicateEmberTurnError,
    EmberProposalConflictError,
    EmberTurnRunningError,
    NotFoundError,
)
from skyvern.forge.sdk.db.id import generate_credential_parameter_id
from skyvern.forge.sdk.db.models import (
    ActionModel,
    AISuggestionModel,
    AWSSecretParameterModel,
    AzureVaultCredentialParameterModel,
    Base,
    BitwardenCreditCardDataParameterModel,
    BitwardenLoginCredentialParameterModel,
    BitwardenSensitiveInformationParameterModel,
    CredentialParameterModel,
    EmberChatMessageModel,
    EmberChatModel,
    EmberCompletionCriteriaSetModel,
    OnePasswordCredentialParameterModel,
    OutputParameterModel,
    TaskGenerationModel,
    WorkflowModel,
    WorkflowParameterModel,
)
from skyvern.forge.sdk.db.repositories.workflow_runs import _folder_access_filter
from skyvern.forge.sdk.db.unstored_run_texts import remember
from skyvern.forge.sdk.db.utils import (
    as_stored_json,
    convert_to_aws_secret_parameter,
    convert_to_ember_chat_message,
    convert_to_output_parameter,
    convert_to_workflow_parameter,
    escape_like_term,
    hydrate_action,
    summarize_ember_chat_title,
)
from skyvern.forge.sdk.ember.ask_user import (
    QUESTION_CLIENT_GRACE,
    AccountGroupDecision,
    CredentialDeleteOutcome,
    QuestionInteraction,
    QuestionResponse,
    claim_credential_deletion,
    claim_workflow_copy,
    finish_credential_deletion,
    finish_workflow_copy,
    question_claim_lease_expired,
    question_wait_is_live,
    resolve_question_response,
    settle_unrecorded_claim,
)
from skyvern.forge.sdk.ember.completion_criteria_store import criteria_from_json, criterion_authority_projection
from skyvern.forge.sdk.ember.context import ProposalDisposition, TurnNarrativePayload
from skyvern.forge.sdk.schemas.ai_suggestions import AISuggestion
from skyvern.forge.sdk.schemas.ember import (
    EMBER_PROPOSAL_INTERNAL_KEY_PREFIX,
    EMBER_PROPOSAL_METADATA_KEY,
    EMBER_PROPOSAL_YAML_KEY,
    MAX_STEER_MESSAGES_PER_TURN,
    EmberAcceptedTestedRun,
    EmberAttachedFile,
    EmberCandidateDisposition,
    EmberChat,
    EmberChatMessage,
    EmberChatSender,
    EmberChatSummary,
    EmberCompletionCriteriaSet,
    EmberCreatedSpreadsheet,
    EmberMessageFeedbackRating,
    EmberPendingTurn,
    EmberProposalMetadata,
    EmberSteerMessage,
    EmberVideoEvidenceArtifact,
    NonAdoptableCriteriaSet,
    ember_proposal_metadata,
)
from skyvern.forge.sdk.schemas.ember_turn_outcome import (
    EmberBrowserAllocation,
    EmberRequestBrowserAllocations,
    TurnOutcome,
)
from skyvern.forge.sdk.schemas.task_generations import TaskGeneration
from skyvern.forge.sdk.trace import traced
from skyvern.forge.sdk.workflow.models.parameter import (
    PARAMETER_TYPE,
    AWSSecretParameter,
    AzureVaultCredentialParameter,
    BitwardenCreditCardDataParameter,
    BitwardenLoginCredentialParameter,
    BitwardenSensitiveInformationParameter,
    ContextParameter,
    CredentialParameter,
    OnePasswordCredentialParameter,
    OutputParameter,
    WorkflowParameter,
    WorkflowParameterType,
)
from skyvern.forge.sdk.workflow.models.workflow import EMBER_TEST_WORKFLOW_CREATOR
from skyvern.utils.run_data_scrub import (
    ACTION_JSON_SCRUBBED_KEYS,
    scrub_run_text,
    scrub_run_value,
    stored_run_copy,
)
from skyvern.webeye.actions.actions import Action, TargetBox

LOG = structlog.get_logger()

PENDING_TURN_RETENTION = timedelta(days=30)
# ponytail: SQLite has no advisory locks and runs in one process, so an in-process set stands in.
_SQLITE_FINALISING_TURNS: set[str] = set()


EMBER_TURN_FINALISATION_LOCK_PREFIX = "copilot_turn_finalisation"


def _turn_finalisation_lock_key(workflow_copilot_chat_id: str, turn_id: str) -> str:
    return f"{EMBER_TURN_FINALISATION_LOCK_PREFIX}:{workflow_copilot_chat_id}:{turn_id}"


async def _turn_finalisation_held(session: AsyncSession, key: str) -> bool:
    if session.bind is not None and session.bind.dialect.name == "sqlite":
        return key in _SQLITE_FINALISING_TURNS
    acquired = await session.scalar(text("SELECT pg_try_advisory_xact_lock(hashtext(:key))"), {"key": key})
    return not acquired


def _pending_turn_id_for_idempotency_digest(
    pending_turns: Mapping[str, object], idempotency_digest: str | None
) -> str | None:
    if not idempotency_digest:
        return None
    for turn_id, value in pending_turns.items():
        if isinstance(value, Mapping) and value.get("idempotency_digest") == idempotency_digest:
            return turn_id
    return None


def _completed_turn_id_for_idempotency_digest(
    turn_outcomes: list[object], idempotency_digest: str | None
) -> str | None:
    if not idempotency_digest:
        return None
    for value in turn_outcomes:
        if not isinstance(value, Mapping) or value.get("idempotency_digest") != idempotency_digest:
            continue
        turn_id = value.get("copilot_turn_id")
        return turn_id if isinstance(turn_id, str) and turn_id else None
    return None


def _floor_rekeyed_association_is_coherent(item: Mapping[str, object]) -> bool:
    marker_present = "requested_output_floor_rekeyed" in item
    path_present = "floor_rekeyed_from_path" in item
    if not marker_present and not path_present:
        return True
    return (
        marker_present
        and path_present
        and item["requested_output_floor_rekeyed"] is True
        and isinstance(item["floor_rekeyed_from_path"], str)
    )


def _decode_completion_criteria_set(
    row: EmberCompletionCriteriaSetModel,
) -> EmberCompletionCriteriaSet | NonAdoptableCriteriaSet:
    """A current or v1 row adopts only when every recorded criterion decodes without loss."""
    raw_criteria = row.criteria
    try:
        if isinstance(raw_criteria, list):
            current = EmberCompletionCriteriaSet.model_validate(row)
            inner = current.criteria
            is_v1_envelope = False
        elif (
            isinstance(raw_criteria, dict)
            and raw_criteria.get("contract_version") == 1
            and isinstance(raw_criteria.get("criteria"), list)
        ):
            inner = raw_criteria["criteria"]
            current = None
            is_v1_envelope = True
        else:
            inner = None
            current = None
            is_v1_envelope = False

        decoded = criteria_from_json(inner)
        if inner is not None and (
            (is_v1_envelope and not inner)
            or len(decoded) != len(inner)
            or any(
                not _floor_rekeyed_association_is_coherent(item)
                or any(
                    field in item and item[field] != canonical_value
                    for field, canonical_value in criterion_authority_projection(
                        criterion,
                        stored_item=item,
                    ).items()
                )
                or ("antecedent_family" in item and item["antecedent_family"] is None)
                for item, criterion in zip(inner, decoded)
            )
        ):
            return NonAdoptableCriteriaSet(
                reason="undecodable_v1_criteria",
                completion_criteria_set_id=row.completion_criteria_set_id,
                goal_epoch=row.goal_epoch,
            )
        if current is not None:
            return current
        if is_v1_envelope:
            return EmberCompletionCriteriaSet(
                completion_criteria_set_id=row.completion_criteria_set_id,
                organization_id=row.organization_id,
                workflow_copilot_chat_id=row.ember_chat_id,
                goal_epoch=row.goal_epoch,
                status=row.status,
                criteria=inner,
                source_turn_id=row.source_turn_id,
                source_goal_text=row.source_goal_text,
                consecutive_all_no_evidence=row.consecutive_all_no_evidence,
                tripwire_fired=row.tripwire_fired,
                last_fully_satisfied_workflow_yaml=row.last_fully_satisfied_workflow_yaml,
                superseded_by_set_id=row.superseded_by_set_id,
                superseded_at=row.superseded_at,
                supersede_reason=row.supersede_reason,
                created_at=row.created_at,
                modified_at=row.modified_at,
            )
    except Exception:
        LOG.warning(
            "ember completion criteria set decode raised; treating row as unknown shape",
            completion_criteria_set_id=row.completion_criteria_set_id,
            goal_epoch=row.goal_epoch,
            exc_info=True,
        )
    return NonAdoptableCriteriaSet(
        reason="unknown_shape",
        completion_criteria_set_id=row.completion_criteria_set_id,
        goal_epoch=row.goal_epoch,
    )


def _parse_pending_turn_timestamp(value: object) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


async def _ended_ember_turn_ids(
    session: AsyncSession, organization_id: str, chat_ids: Collection[str], turn_ids: Collection[str]
) -> set[str]:
    # A turn whose outcome is saved has ended even if clearing its pending entry failed, as chat-history reads it.
    outcome_turn_id = EmberChatMessageModel.turn_outcome["copilot_turn_id"].as_string()
    return set(
        await session.scalars(
            select(outcome_turn_id)
            .where(EmberChatMessageModel.organization_id == organization_id)
            .where(EmberChatMessageModel.ember_chat_id.in_(list(chat_ids)))
            .where(outcome_turn_id.in_(list(turn_ids)))
        )
    )


def _prune_pending_turns(pending_turns: object) -> dict[str, Any]:
    """Drop markers too old to still be worth reconciling, so the column cannot grow without bound."""
    if not isinstance(pending_turns, dict):
        return {}
    now = datetime.now(timezone.utc)
    cutoff = now - PENDING_TURN_RETENTION
    kept: dict[str, Any] = {}
    for turn_id, entry in pending_turns.items():
        if not isinstance(entry, dict):
            continue
        started_at = _parse_pending_turn_timestamp(entry.get("started_at"))
        last_activity = started_at
        live_question = False
        for question in entry.get("question_interactions") or []:
            if not isinstance(question, dict):
                continue
            review = question.get("credential_delete_review") or question.get("workflow_copy_review") or {}
            for stamp in (question.get("resolved_at"), review.get("claimed_at")):
                activity_at = _parse_pending_turn_timestamp(stamp)
                if activity_at is not None:
                    last_activity = max(last_activity, activity_at) if last_activity else activity_at
            client_seen = _parse_pending_turn_timestamp(
                entry.get("question_client_seen_at")
            ) or _parse_pending_turn_timestamp(question.get("created_at"))
            live_question = live_question or (
                question.get("status") == "pending"
                and question_wait_is_live(_parse_pending_turn_timestamp(entry.get("question_heartbeat_at")), now)
                and client_seen is not None
                and now - client_seen < QUESTION_CLIENT_GRACE
            )
        if last_activity is not None and last_activity < cutoff and not live_question:
            continue
        kept[turn_id] = entry
    return kept


def _dump_attached_files(attached_files: list[EmberAttachedFile] | None) -> list[dict[str, Any]] | None:
    # ``available`` is resolved fresh on every read, so persisting it would age into a lie.
    if not attached_files:
        return None
    return [attached.model_dump(mode="json", exclude={"available"}) for attached in attached_files]


def _action_payload_with_run_text_scrubbed(action: Action) -> dict[str, Any]:
    payload = redact_new_account_passwords_as_note(action.model_dump())
    for key in ACTION_JSON_SCRUBBED_KEYS:
        payload[key] = scrub_run_value(payload.get(key), action.workflow_run_id, redacted_inputs=False)
    return payload


class WorkflowParametersRepository(BaseRepository):
    """Database operations for workflow parameters, copilot chat, task generation, actions, and runs."""

    def __init__(
        self,
        session_factory: _SessionFactory,
        debug_enabled: bool = False,
        is_retryable_error_fn: Callable[[SQLAlchemyError], bool] | None = None,
        db_engine: AsyncEngine | None = None,
    ) -> None:
        super().__init__(session_factory, debug_enabled, is_retryable_error_fn)
        self._db_engine = db_engine

    @db_operation("create_workflow_parameter")
    async def create_workflow_parameter(
        self,
        workflow_id: str,
        workflow_parameter_type: WorkflowParameterType,
        key: str,
        default_value: Any,
        description: str | None = None,
    ) -> WorkflowParameter:
        async with self.Session() as session:
            if default_value is None:
                pass
            elif workflow_parameter_type == WorkflowParameterType.JSON:
                default_value = json.dumps(default_value)
            else:
                default_value = str(default_value)
            workflow_parameter = WorkflowParameterModel(
                workflow_id=workflow_id,
                workflow_parameter_type=workflow_parameter_type,
                key=key,
                default_value=default_value,
                description=description,
            )
            session.add(workflow_parameter)
            await session.commit()
            await session.refresh(workflow_parameter)
            return convert_to_workflow_parameter(workflow_parameter, self.debug_enabled)

    @db_operation("create_aws_secret_parameter")
    async def create_aws_secret_parameter(
        self,
        workflow_id: str,
        key: str,
        aws_key: str,
        description: str | None = None,
    ) -> AWSSecretParameter:
        async with self.Session() as session:
            aws_secret_parameter = AWSSecretParameterModel(
                workflow_id=workflow_id,
                key=key,
                aws_key=aws_key,
                description=description,
            )
            session.add(aws_secret_parameter)
            await session.commit()
            await session.refresh(aws_secret_parameter)
            return convert_to_aws_secret_parameter(aws_secret_parameter)

    @db_operation("create_output_parameter")
    async def create_output_parameter(
        self,
        workflow_id: str,
        key: str,
        description: str | None = None,
    ) -> OutputParameter:
        async with self.Session() as session:
            output_parameter = OutputParameterModel(
                key=key,
                description=description,
                workflow_id=workflow_id,
            )
            session.add(output_parameter)
            await session.commit()
            await session.refresh(output_parameter)
            return convert_to_output_parameter(output_parameter)

    @staticmethod
    def _convert_parameter_to_model(parameter: PARAMETER_TYPE) -> Base:
        """Convert a parameter object to its corresponding SQLAlchemy model."""
        if isinstance(parameter, WorkflowParameter):
            if parameter.default_value is None:
                default_value = None
            elif parameter.workflow_parameter_type == WorkflowParameterType.JSON:
                default_value = json.dumps(parameter.default_value)
            else:
                default_value = str(parameter.default_value)
            return WorkflowParameterModel(
                workflow_parameter_id=parameter.workflow_parameter_id,
                workflow_parameter_type=parameter.workflow_parameter_type.value,
                key=parameter.key,
                description=parameter.description,
                workflow_id=parameter.workflow_id,
                default_value=default_value,
                sensitivity=parameter.sensitivity.value,
                deleted_at=parameter.deleted_at,
            )
        elif isinstance(parameter, OutputParameter):
            return OutputParameterModel(
                output_parameter_id=parameter.output_parameter_id,
                key=parameter.key,
                description=parameter.description,
                workflow_id=parameter.workflow_id,
                deleted_at=parameter.deleted_at,
            )
        elif isinstance(parameter, AWSSecretParameter):
            return AWSSecretParameterModel(
                aws_secret_parameter_id=parameter.aws_secret_parameter_id,
                workflow_id=parameter.workflow_id,
                key=parameter.key,
                description=parameter.description,
                aws_key=parameter.aws_key,
                deleted_at=parameter.deleted_at,
            )
        elif isinstance(parameter, BitwardenLoginCredentialParameter):
            now = naive_utc_now()
            return BitwardenLoginCredentialParameterModel(
                bitwarden_login_credential_parameter_id=parameter.bitwarden_login_credential_parameter_id,
                workflow_id=parameter.workflow_id,
                key=parameter.key,
                description=parameter.description,
                bitwarden_client_id_aws_secret_key=parameter.bitwarden_client_id_aws_secret_key,
                bitwarden_client_secret_aws_secret_key=parameter.bitwarden_client_secret_aws_secret_key,
                bitwarden_master_password_aws_secret_key=parameter.bitwarden_master_password_aws_secret_key,
                bitwarden_collection_id=parameter.bitwarden_collection_id,
                bitwarden_item_id=parameter.bitwarden_item_id,
                url_parameter_key=parameter.url_parameter_key,
                totp_identifier=parameter.totp_identifier,
                created_at=to_naive_utc(parameter.created_at) or now,
                modified_at=to_naive_utc(parameter.modified_at) or now,
                deleted_at=to_naive_utc(parameter.deleted_at),
            )
        elif isinstance(parameter, BitwardenSensitiveInformationParameter):
            return BitwardenSensitiveInformationParameterModel(
                bitwarden_sensitive_information_parameter_id=parameter.bitwarden_sensitive_information_parameter_id,
                workflow_id=parameter.workflow_id,
                key=parameter.key,
                description=parameter.description,
                bitwarden_client_id_aws_secret_key=parameter.bitwarden_client_id_aws_secret_key,
                bitwarden_client_secret_aws_secret_key=parameter.bitwarden_client_secret_aws_secret_key,
                bitwarden_master_password_aws_secret_key=parameter.bitwarden_master_password_aws_secret_key,
                bitwarden_collection_id=parameter.bitwarden_collection_id,
                bitwarden_identity_key=parameter.bitwarden_identity_key,
                bitwarden_identity_fields=parameter.bitwarden_identity_fields,
                deleted_at=parameter.deleted_at,
            )
        elif isinstance(parameter, BitwardenCreditCardDataParameter):
            return BitwardenCreditCardDataParameterModel(
                bitwarden_credit_card_data_parameter_id=parameter.bitwarden_credit_card_data_parameter_id,
                workflow_id=parameter.workflow_id,
                key=parameter.key,
                description=parameter.description,
                bitwarden_client_id_aws_secret_key=parameter.bitwarden_client_id_aws_secret_key,
                bitwarden_client_secret_aws_secret_key=parameter.bitwarden_client_secret_aws_secret_key,
                bitwarden_master_password_aws_secret_key=parameter.bitwarden_master_password_aws_secret_key,
                bitwarden_collection_id=parameter.bitwarden_collection_id,
                bitwarden_item_id=parameter.bitwarden_item_id,
                deleted_at=parameter.deleted_at,
            )
        elif isinstance(parameter, CredentialParameter):
            return CredentialParameterModel(
                credential_parameter_id=parameter.credential_parameter_id,
                workflow_id=parameter.workflow_id,
                key=parameter.key,
                description=parameter.description,
                credential_id=parameter.credential_id,
                credential_ids=parameter.credential_ids,
                selection_strategy=parameter.selection_strategy,
                fallback_credential_ids=parameter.fallback_credential_ids,
                fallback_trigger=parameter.fallback_trigger,
                deleted_at=parameter.deleted_at,
            )
        elif isinstance(parameter, OnePasswordCredentialParameter):
            now = naive_utc_now()
            return OnePasswordCredentialParameterModel(
                onepassword_credential_parameter_id=parameter.onepassword_credential_parameter_id,
                workflow_id=parameter.workflow_id,
                key=parameter.key,
                description=parameter.description,
                vault_id=parameter.vault_id,
                item_id=parameter.item_id,
                totp_identifier=parameter.totp_identifier,
                created_at=to_naive_utc(parameter.created_at) or now,
                modified_at=to_naive_utc(parameter.modified_at) or now,
                deleted_at=to_naive_utc(parameter.deleted_at),
            )
        elif isinstance(parameter, AzureVaultCredentialParameter):
            return AzureVaultCredentialParameterModel(
                azure_vault_credential_parameter_id=parameter.azure_vault_credential_parameter_id,
                workflow_id=parameter.workflow_id,
                key=parameter.key,
                description=parameter.description,
                vault_name=parameter.vault_name,
                username_key=parameter.username_key,
                password_key=parameter.password_key,
                totp_secret_key=parameter.totp_secret_key,
                deleted_at=parameter.deleted_at,
            )
        else:
            raise ValueError(f"Unsupported workflow definition parameter type: {type(parameter).__name__}")

    @db_operation("save_workflow_definition_parameters")
    async def save_workflow_definition_parameters(self, parameters: list[PARAMETER_TYPE]) -> None:
        """Save multiple workflow definition parameters in a single transaction."""

        # ContextParameter is not persisted
        parameters_to_save = [p for p in parameters if not isinstance(p, ContextParameter)]
        if not parameters_to_save:
            return

        async with self.Session() as session:
            for parameter in parameters_to_save:
                model = self._convert_parameter_to_model(parameter)
                session.add(model)
            await session.commit()

    @staticmethod
    def _encode_workflow_parameter_default(parameter: WorkflowParameter) -> str | None:
        if parameter.default_value is None:
            return None
        if parameter.workflow_parameter_type == WorkflowParameterType.JSON:
            return json.dumps(parameter.default_value)
        return str(parameter.default_value)

    @staticmethod
    async def _reconcile_definition_parameters_in_session(
        session: Any,
        workflow_id: str,
        parameters: list[PARAMETER_TYPE],
    ) -> None:
        """Reconcile persisted WorkflowParameter + OutputParameter rows, and each CredentialParameter row's
        ``credential_id`` binding, against ``parameters``.

        Preserves primary keys on in-place updates (workflow-run FKs reference
        them) and mutates each matched incoming parameter so its ID equals the
        DB row's ID — the caller must re-serialize ``workflow_definition``
        AFTER this call so the JSON carries the preserved IDs.
        """
        desired_workflow_params: list[WorkflowParameter] = [p for p in parameters if isinstance(p, WorkflowParameter)]
        desired_output_params: list[OutputParameter] = [p for p in parameters if isinstance(p, OutputParameter)]

        existing_workflow_rows = (
            await session.scalars(select(WorkflowParameterModel).filter_by(workflow_id=workflow_id))
        ).all()
        existing_by_identity: dict[tuple[str, str], WorkflowParameterModel] = {}
        existing_by_key_all_types: dict[str, list[WorkflowParameterModel]] = {}
        for row in existing_workflow_rows:
            existing_by_identity[(row.key, row.workflow_parameter_type)] = row
            existing_by_key_all_types.setdefault(row.key, []).append(row)

        desired_workflow_keys: set[str] = set()
        # Naive UTC to match the column's `datetime.utcnow` default.
        now = datetime.now(timezone.utc).replace(tzinfo=None)

        for parameter in desired_workflow_params:
            desired_workflow_keys.add(parameter.key)
            encoded_default = WorkflowParametersRepository._encode_workflow_parameter_default(parameter)
            type_value = parameter.workflow_parameter_type.value
            existing = existing_by_identity.get((parameter.key, type_value))
            if existing is not None:
                existing.description = parameter.description
                existing.default_value = encoded_default
                existing.sensitivity = parameter.sensitivity.value
                if existing.deleted_at is not None:
                    existing.deleted_at = None
                parameter.workflow_parameter_id = existing.workflow_parameter_id
                for other in existing_by_key_all_types.get(parameter.key, []):
                    if other is existing:
                        continue
                    if other.deleted_at is None:
                        other.deleted_at = now
                continue

            for other in existing_by_key_all_types.get(parameter.key, []):
                if other.deleted_at is None:
                    other.deleted_at = now
            new_row = WorkflowParameterModel(
                workflow_parameter_id=parameter.workflow_parameter_id,
                workflow_parameter_type=type_value,
                key=parameter.key,
                description=parameter.description,
                workflow_id=workflow_id,
                default_value=encoded_default,
                sensitivity=parameter.sensitivity.value,
            )
            session.add(new_row)

        for row in existing_workflow_rows:
            if row.key in desired_workflow_keys:
                continue
            if row.deleted_at is None:
                row.deleted_at = now

        existing_output_rows = (
            await session.scalars(select(OutputParameterModel).filter_by(workflow_id=workflow_id))
        ).all()
        existing_output_by_key: dict[str, OutputParameterModel] = {row.key: row for row in existing_output_rows}
        desired_output_keys: set[str] = set()
        for parameter in desired_output_params:
            desired_output_keys.add(parameter.key)
            existing = existing_output_by_key.get(parameter.key)
            if existing is not None:
                existing.description = parameter.description
                if existing.deleted_at is not None:
                    existing.deleted_at = None
                # Blocks in workflow_definition hold the same OutputParameter
                # instance (see workflow_definition_converter.block_yaml_to_block),
                # so this patch aligns every block reference on re-serialize.
                parameter.output_parameter_id = existing.output_parameter_id
                continue
            new_row = OutputParameterModel(
                output_parameter_id=parameter.output_parameter_id,
                key=parameter.key,
                description=parameter.description,
                workflow_id=workflow_id,
            )
            session.add(new_row)

        for row in existing_output_rows:
            if row.key in desired_output_keys:
                continue
            if row.deleted_at is None:
                row.deleted_at = now

        desired_credentials = {p.key: p for p in parameters if isinstance(p, CredentialParameter)}
        live_credential_rows = (
            await session.scalars(
                select(CredentialParameterModel)
                .filter_by(workflow_id=workflow_id)
                .where(CredentialParameterModel.deleted_at.is_(None))
            )
        ).all()
        for row in live_credential_rows:
            desired = desired_credentials.pop(row.key, None)
            if desired is None:
                row.deleted_at = now
            elif row.credential_id != desired.credential_id:
                # Run search dates a binding by its row, so the replaced credential stays as a closed row.
                session.add(
                    CredentialParameterModel(
                        workflow_id=workflow_id,
                        key=row.key,
                        credential_id=row.credential_id,
                        created_at=row.created_at,
                        deleted_at=now,
                    )
                )
                row.credential_id = desired.credential_id
                row.created_at = now
        for parameter in desired_credentials.values():
            parameter_id = parameter.credential_parameter_id
            if await session.get(CredentialParameterModel, parameter_id) is not None:
                parameter_id = generate_credential_parameter_id()
            session.add(
                CredentialParameterModel(
                    credential_parameter_id=parameter_id,
                    workflow_id=workflow_id,
                    key=parameter.key,
                    description=parameter.description,
                    credential_id=parameter.credential_id,
                    credential_ids=parameter.credential_ids,
                    selection_strategy=parameter.selection_strategy,
                    fallback_credential_ids=parameter.fallback_credential_ids,
                    fallback_trigger=parameter.fallback_trigger,
                )
            )

    @db_operation("get_workflow_output_parameters")
    async def get_workflow_output_parameters(self, workflow_id: str) -> list[OutputParameter]:
        async with self.Session() as session:
            output_parameters = (
                await session.scalars(
                    select(OutputParameterModel)
                    .filter_by(workflow_id=workflow_id)
                    .where(OutputParameterModel.deleted_at.is_(None))
                )
            ).all()
            return [convert_to_output_parameter(parameter) for parameter in output_parameters]

    @db_operation("get_workflow_output_parameters_by_ids")
    async def get_workflow_output_parameters_by_ids(self, output_parameter_ids: list[str]) -> list[OutputParameter]:
        async with self.Session() as session:
            output_parameters = (
                await session.scalars(
                    select(OutputParameterModel).filter(
                        OutputParameterModel.output_parameter_id.in_(output_parameter_ids)
                    )
                )
            ).all()
            return [convert_to_output_parameter(parameter) for parameter in output_parameters]

    @db_operation("get_workflow_parameters")
    async def get_workflow_parameters(self, workflow_id: str) -> list[WorkflowParameter]:
        async with self.Session() as session:
            workflow_parameters = (
                await session.scalars(
                    select(WorkflowParameterModel)
                    .filter_by(workflow_id=workflow_id)
                    .where(WorkflowParameterModel.deleted_at.is_(None))
                )
            ).all()
            return [convert_to_workflow_parameter(parameter) for parameter in workflow_parameters]

    @db_operation("get_workflow_parameter")
    async def get_workflow_parameter(
        self, workflow_parameter_id: str, organization_id: str | None = None
    ) -> WorkflowParameter | None:
        async with self.Session() as session:
            if workflow_parameter := (
                await session.scalars(
                    select(WorkflowParameterModel).filter_by(workflow_parameter_id=workflow_parameter_id)
                )
            ).first():
                return convert_to_workflow_parameter(workflow_parameter, self.debug_enabled)
            return None

    @db_operation("get_workflow_parameters_by_ids")
    async def get_workflow_parameters_by_ids(self, workflow_parameter_ids: list[str]) -> list[WorkflowParameter]:
        # Batch equivalent of get_workflow_parameter: matches on id only, without a
        # deleted_at filter, so historical workflow-run lookups still resolve soft-deleted params.
        if not workflow_parameter_ids:
            return []
        async with self.Session() as session:
            workflow_parameters = (
                await session.scalars(
                    select(WorkflowParameterModel).where(
                        WorkflowParameterModel.workflow_parameter_id.in_(workflow_parameter_ids)
                    )
                )
            ).all()
            return [convert_to_workflow_parameter(parameter, self.debug_enabled) for parameter in workflow_parameters]

    @db_operation("create_task_generation")
    async def create_task_generation(
        self,
        organization_id: str,
        user_prompt: str,
        user_prompt_hash: str,
        url: str | None = None,
        navigation_goal: str | None = None,
        navigation_payload: dict[str, Any] | None = None,
        data_extraction_goal: str | None = None,
        extracted_information_schema: dict[str, Any] | None = None,
        suggested_title: str | None = None,
        llm: str | None = None,
        llm_prompt: str | None = None,
        llm_response: str | None = None,
        source_task_generation_id: str | None = None,
    ) -> TaskGeneration:
        async with self.Session() as session:
            new_task_generation = TaskGenerationModel(
                organization_id=organization_id,
                user_prompt=user_prompt,
                user_prompt_hash=user_prompt_hash,
                url=url,
                navigation_goal=navigation_goal,
                navigation_payload=navigation_payload,
                data_extraction_goal=data_extraction_goal,
                extracted_information_schema=extracted_information_schema,
                llm=llm,
                llm_prompt=scrub_run_text(stored_run_copy(llm_prompt, organization_id=organization_id)),
                llm_response=scrub_run_text(stored_run_copy(llm_response, organization_id=organization_id)),
                suggested_title=suggested_title,
                source_task_generation_id=source_task_generation_id,
            )
            session.add(new_task_generation)
            await session.commit()
            await session.refresh(new_task_generation)
            return TaskGeneration.model_validate(new_task_generation)

    @db_operation("create_ai_suggestion")
    async def create_ai_suggestion(
        self,
        organization_id: str,
        ai_suggestion_type: str,
    ) -> AISuggestion:
        async with self.Session() as session:
            new_ai_suggestion = AISuggestionModel(
                organization_id=organization_id,
                ai_suggestion_type=ai_suggestion_type,
            )
            session.add(new_ai_suggestion)
            await session.commit()
            await session.refresh(new_ai_suggestion)
            return AISuggestion.model_validate(new_ai_suggestion)

    @db_operation("create_workflow_copilot_chat")
    async def create_ember_chat(
        self,
        organization_id: str,
        workflow_permanent_id: str,
    ) -> EmberChat:
        async with self.Session() as session:
            new_chat = EmberChatModel(
                organization_id=organization_id,
                workflow_permanent_id=workflow_permanent_id,
            )
            session.add(new_chat)
            await session.commit()
            await session.refresh(new_chat)
            return EmberChat.model_validate(new_chat)

    @db_operation("update_workflow_copilot_chat")
    async def update_ember_chat(
        self,
        organization_id: str,
        workflow_copilot_chat_id: str,
        proposed_workflow: dict | None | object = _UNSET,
        auto_accept: bool | None = None,
        work_plan: list[str] | None | object = _UNSET,
    ) -> EmberChat | None:
        async with self.Session() as session:
            chat = (
                await session.scalars(
                    select(EmberChatModel)
                    .where(EmberChatModel.organization_id == organization_id)
                    .where(EmberChatModel.ember_chat_id == workflow_copilot_chat_id)
                    .with_for_update()
                )
            ).first()
            if not chat:
                return None

            if proposed_workflow is not _UNSET:
                # Callers here read the chat before they write it. An owned candidate published in
                # between owns the row, and only its own compare-and-set may replace it.
                if ember_proposal_metadata(chat.proposed_workflow) is not None and (
                    ember_proposal_metadata(proposed_workflow) is None
                ):
                    raise EmberProposalConflictError(
                        "Copilot proposal is owned by a newer candidate", reason="token_changed"
                    )
                chat.proposed_workflow = proposed_workflow
            if auto_accept is not None:
                chat.auto_accept = auto_accept
            if work_plan is not _UNSET:
                chat.work_plan = work_plan

            await session.commit()
            await session.refresh(chat)
            return EmberChat.model_validate(chat)

    async def _locked_ember_chat(
        self, session: AsyncSession, organization_id: str, workflow_copilot_chat_id: str
    ) -> EmberChatModel:
        chat = (
            await session.scalars(
                select(EmberChatModel)
                .where(EmberChatModel.organization_id == organization_id)
                .where(EmberChatModel.ember_chat_id == workflow_copilot_chat_id)
                .with_for_update()
            )
        ).first()
        if chat is None:
            raise NotFoundError(f"workflow copilot chat {workflow_copilot_chat_id}")
        return chat

    @staticmethod
    def _require_candidate_token(
        proposal: object, expected_owner_turn_id: str | None, expected_revision: int | None
    ) -> EmberProposalMetadata | None:
        current = ember_proposal_metadata(proposal)
        if current is None:
            if isinstance(proposal, Mapping) and EMBER_PROPOSAL_METADATA_KEY in proposal:
                raise EmberProposalConflictError("Copilot proposal metadata is invalid", reason="metadata_invalid")
            if expected_owner_turn_id is not None or expected_revision is not None:
                raise EmberProposalConflictError("Copilot proposal changed", reason="candidate_missing")
            return None
        if current.owner_turn_id != expected_owner_turn_id or current.revision != expected_revision:
            raise EmberProposalConflictError("Copilot proposal changed", reason="token_changed")
        return current

    @db_operation("publish_workflow_copilot_candidate", expected_errors=(EmberProposalConflictError,))
    async def publish_ember_candidate(
        self,
        organization_id: str,
        workflow_copilot_chat_id: str,
        *,
        proposal: dict[str, Any],
        owner_turn_id: str,
        canonical_fingerprint: str,
        canonical_title: str | None,
        disposition: ProposalDisposition,
        expected_owner_turn_id: str | None,
        expected_revision: int | None,
        keep_workflow_run: bool = False,
    ) -> EmberChat:
        async with self.Session() as session:
            chat = await self._locked_ember_chat(session, organization_id, workflow_copilot_chat_id)
            current = self._require_candidate_token(chat.proposed_workflow, expected_owner_turn_id, expected_revision)
            if current is not None and current.claim_is_live(datetime.now(timezone.utc)):
                # The accept between its claim and its canonical write is committing bytes it has
                # already read; replacing them underneath it would make it write a stale workflow.
                raise EmberProposalConflictError("Copilot proposal is being accepted", reason="being_accepted")
            revision = current.revision + 1 if current is not None and current.owner_turn_id == owner_turn_id else 1
            metadata = EmberProposalMetadata(
                owner_turn_id=owner_turn_id,
                revision=revision,
                canonical_fingerprint=canonical_fingerprint,
                canonical_title=canonical_title,
                disposition=disposition,
                workflow_run_id=current.workflow_run_id if keep_workflow_run and current is not None else None,
            )
            chat.proposed_workflow = {
                **proposal,
                EMBER_PROPOSAL_METADATA_KEY: metadata.model_dump(mode="json"),
            }
            await session.commit()
            await session.refresh(chat)
            return EmberChat.model_validate(chat)

    @db_operation("enrich_workflow_copilot_candidate", expected_errors=(EmberProposalConflictError,))
    async def enrich_ember_candidate(
        self,
        organization_id: str,
        workflow_copilot_chat_id: str,
        *,
        proposal: dict[str, Any],
        expected_owner_turn_id: str,
        expected_revision: int,
        disposition: ProposalDisposition,
    ) -> EmberChat:
        async with self.Session() as session:
            chat = await self._locked_ember_chat(session, organization_id, workflow_copilot_chat_id)
            current = self._require_candidate_token(chat.proposed_workflow, expected_owner_turn_id, expected_revision)
            if current is None or not isinstance(chat.proposed_workflow, dict):
                raise EmberProposalConflictError("Copilot proposal changed", reason="candidate_missing")
            if current.claim_is_live(datetime.now(timezone.utc)):
                raise EmberProposalConflictError("Copilot proposal is being accepted", reason="being_accepted")
            if chat.proposed_workflow.get(EMBER_PROPOSAL_YAML_KEY) != proposal.get(EMBER_PROPOSAL_YAML_KEY):
                raise EmberProposalConflictError("Copilot proposal bytes changed", reason="bytes_changed")
            current_workflow = {
                key: value
                for key, value in chat.proposed_workflow.items()
                if not key.startswith(EMBER_PROPOSAL_INTERNAL_KEY_PREFIX)
            }
            proposed_workflow = {
                key: value for key, value in proposal.items() if not key.startswith(EMBER_PROPOSAL_INTERNAL_KEY_PREFIX)
            }
            if current_workflow != proposed_workflow:
                raise EmberProposalConflictError("Copilot proposal content changed", reason="content_changed")
            metadata = current.model_copy(update={"disposition": disposition})
            chat.proposed_workflow = {
                **proposal,
                EMBER_PROPOSAL_METADATA_KEY: metadata.model_dump(mode="json"),
            }
            await session.commit()
            await session.refresh(chat)
            return EmberChat.model_validate(chat)

    @db_operation("bind_workflow_copilot_candidate_run", expected_errors=(EmberProposalConflictError,))
    async def bind_ember_candidate_run(
        self,
        organization_id: str,
        workflow_copilot_chat_id: str,
        *,
        expected_owner_turn_id: str,
        expected_revision: int,
        expected_workflow_yaml: str,
        workflow_run_id: str,
        expected_workflow_run_id: str | None | _Unset = _UNSET,
    ) -> EmberChat:
        async with self.Session() as session:
            chat = await self._locked_ember_chat(session, organization_id, workflow_copilot_chat_id)
            current = self._require_candidate_token(chat.proposed_workflow, expected_owner_turn_id, expected_revision)
            if current is None or not isinstance(chat.proposed_workflow, dict):
                raise EmberProposalConflictError("Copilot proposal changed", reason="candidate_missing")
            if current.claim_is_live(datetime.now(timezone.utc)):
                raise EmberProposalConflictError("Copilot proposal is being accepted", reason="being_accepted")
            if chat.proposed_workflow.get(EMBER_PROPOSAL_YAML_KEY) != expected_workflow_yaml:
                raise EmberProposalConflictError("Copilot proposal bytes changed", reason="bytes_changed")
            if expected_workflow_run_id is not _UNSET and current.workflow_run_id != expected_workflow_run_id:
                raise EmberProposalConflictError("Copilot proposal run changed", reason="run_bound")
            # A new run is not yet proof. Turn end re-records the disposition from its result, but a turn
            # that exits without one must not leave a stale Tested beside this run.
            proven = current.disposition in ("review_tested", "auto_applicable")
            metadata = current.model_copy(
                update={
                    "workflow_run_id": workflow_run_id,
                    "disposition": "review_untested" if proven else current.disposition,
                }
            )
            chat.proposed_workflow = {
                **chat.proposed_workflow,
                EMBER_PROPOSAL_METADATA_KEY: metadata.model_dump(mode="json"),
            }
            await session.commit()
            await session.refresh(chat)
            return EmberChat.model_validate(chat)

    @db_operation("claim_workflow_copilot_candidate", expected_errors=(EmberProposalConflictError,))
    async def claim_ember_candidate(
        self,
        organization_id: str,
        workflow_copilot_chat_id: str,
        *,
        expected_owner_turn_id: str,
        expected_revision: int,
    ) -> EmberChat:
        async with self.Session() as session:
            chat = await self._locked_ember_chat(session, organization_id, workflow_copilot_chat_id)
            current = self._require_candidate_token(chat.proposed_workflow, expected_owner_turn_id, expected_revision)
            if current is None or not isinstance(chat.proposed_workflow, dict):
                raise EmberProposalConflictError("Copilot proposal changed", reason="candidate_missing")
            if current.claim_is_live(datetime.now(timezone.utc)):
                raise EmberProposalConflictError("Copilot proposal is being accepted", reason="being_accepted")
            metadata = current.model_copy(update={"disposition": "accepting", "claimed_at": datetime.now(timezone.utc)})
            chat.proposed_workflow = {
                **chat.proposed_workflow,
                EMBER_PROPOSAL_METADATA_KEY: metadata.model_dump(mode="json"),
            }
            await session.commit()
            await session.refresh(chat)
            return EmberChat.model_validate(chat)

    @db_operation("claim_untokened_workflow_copilot_candidate", expected_errors=(EmberProposalConflictError,))
    async def claim_untokened_ember_candidate(
        self,
        organization_id: str,
        workflow_copilot_chat_id: str,
        *,
        expected_proposal: dict[str, Any],
        owner_turn_id: str,
    ) -> tuple[EmberChat, int | None]:
        """Tokens a tokenless proposal, already claimed, and returns the saved version read in the claim's transaction."""
        async with self.Session() as session:
            chat = await self._locked_ember_chat(session, organization_id, workflow_copilot_chat_id)
            if chat.proposed_workflow != expected_proposal:
                raise EmberProposalConflictError("Copilot proposal changed", reason="content_changed")
            # The proposal records no base, so this is the only version Accept can hold a later save against.
            # Same filter as WorkflowsRepository.get_workflow_by_permanent_id, the read expected_version uses.
            base_version = await session.scalar(
                select(WorkflowModel.version)
                .where(WorkflowModel.organization_id == organization_id)
                .where(WorkflowModel.workflow_permanent_id == chat.workflow_permanent_id)
                .where(WorkflowModel.deleted_at.is_(None))
                .where(or_(WorkflowModel.created_by.is_(None), WorkflowModel.created_by != EMBER_TEST_WORKFLOW_CREATOR))
                .order_by(WorkflowModel.version.desc())
                .limit(1)
            )
            # It was published against no recorded canonical, so the token records none. An empty fingerprint
            # never matches, which keeps reads from showing it while claimed or after a write whose clear failed.
            metadata = EmberProposalMetadata(
                owner_turn_id=owner_turn_id,
                revision=1,
                canonical_fingerprint="",
                disposition="accepting",
                claimed_at=datetime.now(timezone.utc),
            )
            chat.proposed_workflow = {
                **expected_proposal,
                EMBER_PROPOSAL_METADATA_KEY: metadata.model_dump(mode="json"),
            }
            await session.commit()
            await session.refresh(chat)
            return EmberChat.model_validate(chat), base_version

    @db_operation("release_workflow_copilot_candidate_claim", expected_errors=(EmberProposalConflictError,))
    async def release_ember_candidate_claim(
        self,
        organization_id: str,
        workflow_copilot_chat_id: str,
        *,
        expected_owner_turn_id: str,
        expected_revision: int,
        expected_claimed_at: datetime | None,
        disposition: ProposalDisposition,
        restore_untokened: bool = False,
    ) -> EmberChat:
        async with self.Session() as session:
            chat = await self._locked_ember_chat(session, organization_id, workflow_copilot_chat_id)
            current = self._require_candidate_token(chat.proposed_workflow, expected_owner_turn_id, expected_revision)
            # The token names the candidate and survives a takeover, so only the claim timestamp
            # tells one holder's claim from its successor's.
            if (
                current is None
                or not isinstance(chat.proposed_workflow, dict)
                or current.disposition != "accepting"
                or current.claimed_at != expected_claimed_at
            ):
                raise EmberProposalConflictError("Copilot proposal claim changed", reason="claim_changed")
            if restore_untokened:
                chat.proposed_workflow = {
                    key: value for key, value in chat.proposed_workflow.items() if key != EMBER_PROPOSAL_METADATA_KEY
                }
            else:
                metadata = current.model_copy(update={"disposition": disposition, "claimed_at": None})
                chat.proposed_workflow = {
                    **chat.proposed_workflow,
                    EMBER_PROPOSAL_METADATA_KEY: metadata.model_dump(mode="json"),
                }
            await session.commit()
            await session.refresh(chat)
            return EmberChat.model_validate(chat)

    @db_operation("clear_workflow_copilot_candidate", expected_errors=(EmberProposalConflictError,))
    async def clear_ember_candidate(
        self,
        organization_id: str,
        workflow_copilot_chat_id: str,
        *,
        expected_owner_turn_id: str | None,
        expected_revision: int | None,
        expected_disposition: EmberCandidateDisposition | None = None,
        expected_claimed_at: datetime | None = None,
        auto_accept: bool | None = None,
        record_acceptance: bool = False,
    ) -> EmberChat:
        async with self.Session() as session:
            chat = await self._locked_ember_chat(session, organization_id, workflow_copilot_chat_id)
            current = self._require_candidate_token(chat.proposed_workflow, expected_owner_turn_id, expected_revision)
            if current is not None and (
                (expected_disposition is None and current.claim_is_live(datetime.now(timezone.utc)))
                or (expected_disposition is not None and current.disposition != expected_disposition)
                # A claim the caller named must still be the one it took; see release above.
                or (expected_claimed_at is not None and current.claimed_at != expected_claimed_at)
            ):
                raise EmberProposalConflictError("Copilot proposal disposition changed", reason="disposition_changed")
            if record_acceptance:
                if current is None:
                    raise EmberProposalConflictError(
                        "Copilot proposal has no owner to record", reason="candidate_missing"
                    )
                accepted_turn_ids = list(chat.accepted_turn_ids or [])
                if current.owner_turn_id not in accepted_turn_ids:
                    accepted_turn_ids.append(current.owner_turn_id)
                chat.accepted_turn_ids = accepted_turn_ids
            chat.proposed_workflow = None
            if auto_accept is not None:
                chat.auto_accept = auto_accept
            await session.commit()
            await session.refresh(chat)
            return EmberChat.model_validate(chat)

    @db_operation("get_workflow_copilot_claim_expires_in")
    async def get_ember_claim_expires_in(self, organization_id: str, workflow_permanent_id: str) -> float | None:
        """Seconds left on the longest live Accept claim held by any chat on the workflow."""
        proposal = EmberChatModel.proposed_workflow
        async with self.Session() as session:
            claims = (
                await session.scalars(
                    select(proposal[EMBER_PROPOSAL_METADATA_KEY])
                    .where(EmberChatModel.organization_id == organization_id)
                    .where(EmberChatModel.workflow_permanent_id == workflow_permanent_id)
                    .where(proposal[(EMBER_PROPOSAL_METADATA_KEY, "disposition")].as_string() == "accepting")
                )
            ).all()
        now = datetime.now(timezone.utc)
        remaining = [
            metadata.claim_expires_in(now)
            for claim in claims
            if (metadata := ember_proposal_metadata({EMBER_PROPOSAL_METADATA_KEY: claim})) is not None
        ]
        return max((seconds for seconds in remaining if seconds is not None), default=None)

    @db_operation("create_workflow_copilot_chat_message")
    async def create_ember_chat_message(
        self,
        organization_id: str,
        workflow_copilot_chat_id: str,
        sender: EmberChatSender,
        content: str,
        audio_artifact_id: str | None = None,
        attached_files: list[EmberAttachedFile] | None = None,
        global_llm_context: str | None = None,
        turn_outcome: TurnOutcome | None = None,
        narrative_payload: TurnNarrativePayload | dict[str, Any] | None = None,
    ) -> EmberChatMessage:
        async with self.Session() as session:
            new_message = EmberChatMessageModel(
                ember_chat_id=workflow_copilot_chat_id,
                organization_id=organization_id,
                sender=sender,
                content=content,
                audio_artifact_id=audio_artifact_id,
                attached_files=_dump_attached_files(attached_files),
                global_llm_context=global_llm_context,
                turn_outcome=turn_outcome.model_dump(mode="json") if turn_outcome is not None else None,
                narrative_payload=narrative_payload,
            )
            session.add(new_message)
            await session.commit()
            await session.refresh(new_message)
            return convert_to_ember_chat_message(new_message, self.debug_enabled)

    @db_operation("set_workflow_copilot_chat_message_feedback")
    async def set_ember_chat_message_feedback(
        self,
        organization_id: str,
        workflow_copilot_chat_id: str,
        workflow_copilot_chat_message_id: str,
        rating: EmberMessageFeedbackRating | None,
        reason: str | None,
    ) -> EmberChatMessage | None:
        async with self.Session() as session:
            message = (
                await session.scalars(
                    select(EmberChatMessageModel)
                    .filter(EmberChatMessageModel.organization_id == organization_id)
                    .filter(EmberChatMessageModel.ember_chat_id == workflow_copilot_chat_id)
                    .filter(EmberChatMessageModel.ember_chat_message_id == workflow_copilot_chat_message_id)
                    .filter(EmberChatMessageModel.sender == EmberChatSender.AI)
                )
            ).first()
            if message is None:
                return None
            if rating is None:
                message.feedback_rating = None
                message.feedback_reason = None
                message.feedback_at = None
            else:
                message.feedback_rating = rating
                message.feedback_reason = reason or None
                message.feedback_at = naive_utc_now()
            await session.commit()
            await session.refresh(message)
            return convert_to_ember_chat_message(message, self.debug_enabled)

    @db_operation("start_copilot_turn")
    async def start_ember_turn(
        self,
        organization_id: str,
        workflow_copilot_chat_id: str,
        pending_turn: EmberPendingTurn,
        user_message: str,
        audio_artifact_id: str | None = None,
        attached_files: list[EmberAttachedFile] | None = None,
        sender: EmberChatSender = EmberChatSender.USER,
        cancelled_tokens: Callable[[list[str]], Awaitable[Collection[str]]] | None = None,
        registered_before: list[EmberPendingTurn] | None = None,
    ) -> EmberChatMessage:
        """Write the turn's opening row and its pending marker in one transaction; registered_before receives
        the chat's other pending turns as the locked row held them.

        Two separate commits would leave a crash window in which the user
        message exists with no marker to reconcile it.
        """
        async with self.Session() as session:
            workflow_chats: list[EmberChatModel] = []
            stopped: Collection[str] = ()
            if cancelled_tokens is not None:
                workflow_permanent_id = await session.scalar(
                    select(EmberChatModel.workflow_permanent_id)
                    .where(EmberChatModel.organization_id == organization_id)
                    .where(EmberChatModel.ember_chat_id == workflow_copilot_chat_id)
                )
                on_workflow = (
                    select(EmberChatModel)
                    .where(EmberChatModel.organization_id == organization_id)
                    .where(EmberChatModel.workflow_permanent_id == workflow_permanent_id)
                    .order_by(EmberChatModel.ember_chat_id)
                )
                # Read before any row is locked, so a slow cache behind cancelled_tokens never holds the locks.
                stopped = await cancelled_tokens(
                    [
                        token
                        for pending_turns in await session.scalars(
                            on_workflow.with_only_columns(EmberChatModel.pending_turns)
                        )
                        for entry in _prune_pending_turns(pending_turns).values()
                        if isinstance(token := entry.get("cancel_token"), str) and token
                    ]
                )
                # Every chat on the workflow, locked in one order: two requests in different chats can't both
                # start, and neither holds a row the other locks first.
                workflow_chats = list(await session.scalars(on_workflow.with_for_update()))
                chat = next((row for row in workflow_chats if row.ember_chat_id == workflow_copilot_chat_id), None)
            else:
                chat = (
                    await session.scalars(
                        select(EmberChatModel)
                        .where(EmberChatModel.organization_id == organization_id)
                        .where(EmberChatModel.ember_chat_id == workflow_copilot_chat_id)
                        .with_for_update()
                    )
                ).first()
            if chat is None:
                raise NotFoundError(f"workflow copilot chat {workflow_copilot_chat_id}")
            pending = _prune_pending_turns(chat.pending_turns)
            existing_turn_id = _pending_turn_id_for_idempotency_digest(
                pending,
                pending_turn.idempotency_digest,
            )
            if existing_turn_id is not None:
                raise DuplicateEmberTurnError(existing_turn_id)
            # The turns a new turn would supersede: a stopped one waiting for reconcile no longer counts. A token
            # that appeared after the cache read belongs to a turn that just started, so it counts.
            running = {
                turn_id
                for row in workflow_chats
                for turn_id, entry in _prune_pending_turns(row.pending_turns).items()
                if turn_id != pending_turn.turn_id
                and entry.get("cancel_token")
                and entry["cancel_token"] not in stopped
                and entry.get("recovering_at") is None
            }
            if running and running - await _ended_ember_turn_ids(
                session, organization_id, [row.ember_chat_id for row in workflow_chats], running
            ):
                raise EmberTurnRunningError(workflow_copilot_chat_id)
            if pending_turn.idempotency_digest is not None:
                completed_outcomes = list(
                    await session.scalars(
                        select(EmberChatMessageModel.turn_outcome)
                        .where(EmberChatMessageModel.organization_id == organization_id)
                        .where(EmberChatMessageModel.ember_chat_id == workflow_copilot_chat_id)
                        .where(EmberChatMessageModel.sender == EmberChatSender.AI)
                        .where(EmberChatMessageModel.turn_outcome.is_not(None))
                    )
                )
                completed_turn_id = _completed_turn_id_for_idempotency_digest(
                    completed_outcomes,
                    pending_turn.idempotency_digest,
                )
                if completed_turn_id is not None:
                    raise DuplicateEmberTurnError(completed_turn_id)
            new_message = EmberChatMessageModel(
                ember_chat_id=workflow_copilot_chat_id,
                organization_id=organization_id,
                sender=sender,
                content=user_message,
                audio_artifact_id=audio_artifact_id,
                attached_files=_dump_attached_files(attached_files),
            )
            session.add(new_message)
            await session.flush()
            pending[pending_turn.turn_id] = pending_turn.model_copy(
                update={"user_message_id": new_message.ember_chat_message_id}
            ).model_dump(mode="json")
            if registered_before is not None:
                registered_before.extend(
                    EmberPendingTurn.model_validate(entry)
                    for turn_id, entry in pending.items()
                    if turn_id != pending_turn.turn_id
                )
            chat.pending_turns = pending
            await session.commit()
            await session.refresh(new_message)
            return convert_to_ember_chat_message(new_message, self.debug_enabled)

    async def _locked_question_chat(self, session: AsyncSession, organization_id: str, chat_id: str) -> EmberChatModel:
        chat = (
            await session.scalars(
                select(EmberChatModel)
                .where(EmberChatModel.organization_id == organization_id)
                .where(EmberChatModel.ember_chat_id == chat_id)
                .with_for_update()
            )
        ).first()
        if chat is None:
            raise NotFoundError("Unknown Copilot chat")
        return chat

    @staticmethod
    def _question_in_pending(chat: EmberChatModel, interaction_id: str) -> tuple[EmberPendingTurn, QuestionInteraction]:
        for raw in (chat.pending_turns or {}).values():
            entry = EmberPendingTurn.model_validate(raw)
            for item in entry.question_interactions:
                if item.interaction_id == interaction_id:
                    return entry, item
        raise NotFoundError("Unknown pending Copilot question")

    @staticmethod
    async def _saved_history_questions(
        session: AsyncSession, organization_id: str, chat_id: str, interaction_id: str
    ) -> list[QuestionInteraction]:
        saved = await session.scalars(
            select(EmberChatMessageModel.narrative_payload)
            .where(EmberChatMessageModel.organization_id == organization_id)
            .where(EmberChatMessageModel.ember_chat_id == chat_id)
            .where(EmberChatMessageModel.narrative_payload.is_not(None))
        )
        return [
            QuestionInteraction.model_validate(raw)
            for payload in saved
            for raw in (payload or {}).get("questionInteractions", [])
            if raw.get("interaction_id") == interaction_id
        ]

    @staticmethod
    def _store_question_turn(chat: EmberChatModel, entry: EmberPendingTurn) -> None:
        chat.pending_turns = {**(chat.pending_turns or {}), entry.turn_id: entry.model_dump(mode="json")}

    @staticmethod
    def _expire_question_claims(entry: EmberPendingTurn, now: datetime) -> bool:
        expired = [
            item.interaction_id for item in entry.question_interactions if question_claim_lease_expired(item, now)
        ]
        if expired:
            LOG.warning("ember_question_claim_lease_expired", interaction_ids=expired)
            entry.question_interactions = [
                settle_unrecorded_claim(item) if item.interaction_id in expired else item
                for item in entry.question_interactions
            ]
        return bool(expired)

    @staticmethod
    def _question_in_entry(entry: EmberPendingTurn, interaction_id: str) -> QuestionInteraction:
        return next(item for item in entry.question_interactions if item.interaction_id == interaction_id)

    @classmethod
    def _expire_absent_question_client(cls, entry: EmberPendingTurn, now: datetime) -> bool:
        expired = cls._expire_question_claims(entry, now)
        for item in entry.question_interactions:
            if item.awaiting_answer and now >= entry.question_client_deadline(item):
                item.status = "interrupted"
                expired = True
        return expired

    @db_operation("refresh_copilot_question_client")
    async def refresh_ember_question_client(
        self, organization_id: str, chat_id: str, seen_turn_ids: Collection[str] | None = None
    ) -> dict[str, EmberPendingTurn]:
        """Expire absent-client questions on every turn; mark the client seen only on `seen_turn_ids` (None: all)."""
        async with self.Session() as session:
            chat = await self._locked_question_chat(session, organization_id, chat_id)
            now = datetime.now(timezone.utc)
            entries = {key: EmberPendingTurn.model_validate(raw) for key, raw in (chat.pending_turns or {}).items()}
            for entry in entries.values():
                expired = self._expire_absent_question_client(entry, now)
                pending = any(item.status == "pending" for item in entry.question_interactions) and (
                    seen_turn_ids is None or entry.turn_id in seen_turn_ids
                )
                if pending:
                    entry.question_client_seen_at = now
                if expired or pending:
                    self._store_question_turn(chat, entry)
            await session.commit()
            return entries

    @db_operation("start_copilot_question")
    async def start_ember_question(self, organization_id: str, chat_id: str, interaction: QuestionInteraction) -> None:
        async with self.Session() as session:
            chat = await self._locked_question_chat(session, organization_id, chat_id)
            raw = (chat.pending_turns or {}).get(interaction.turn_id)
            if raw is None:
                raise ValueError("The Copilot execution has ended")
            entry = EmberPendingTurn.model_validate(raw)
            if any(item.tool_call_id == interaction.tool_call_id for item in entry.question_interactions):
                raise ValueError("This tool call already has a question")
            entry.question_interactions.append(interaction)
            entry.question_heartbeat_at = datetime.now(timezone.utc)
            entry.question_client_seen_at = entry.question_heartbeat_at
            self._store_question_turn(chat, entry)
            await session.commit()

    @db_operation("poll_copilot_question")
    async def poll_ember_question(self, organization_id: str, chat_id: str, interaction_id: str) -> QuestionInteraction:
        async with self.Session() as session:
            chat = await self._locked_question_chat(session, organization_id, chat_id)
            entry, item = self._question_in_pending(chat, interaction_id)
            now = datetime.now(timezone.utc)
            if self._expire_absent_question_client(entry, now):
                self._store_question_turn(chat, entry)
                await session.commit()
                return self._question_in_entry(entry, interaction_id)
            if item.status == "pending" and (
                entry.question_heartbeat_at is None or now - entry.question_heartbeat_at >= timedelta(seconds=5)
            ):
                entry.question_heartbeat_at = now
                self._store_question_turn(chat, entry)
                await session.commit()
            return item

    @db_operation("resolve_copilot_question")
    async def resolve_ember_question(
        self,
        organization_id: str,
        chat_id: str,
        interaction_id: str,
        response: QuestionResponse,
        *,
        account_group_decision: AccountGroupDecision | None = None,
        preflight_only: bool = False,
    ) -> QuestionInteraction:
        """Validate before external screening, then recheck and commit the screened reply."""
        async with self.Session() as session:
            chat = await self._locked_question_chat(session, organization_id, chat_id)
            try:
                entry, item = self._question_in_pending(chat, interaction_id)
            except NotFoundError:
                payloads = await session.scalars(
                    select(EmberChatMessageModel.narrative_payload)
                    .where(EmberChatMessageModel.organization_id == organization_id)
                    .where(EmberChatMessageModel.ember_chat_id == chat_id)
                )
                for payload in payloads:
                    for raw in (payload or {}).get("questionInteractions", []):
                        recorded = QuestionInteraction.model_validate(raw)
                        if recorded.interaction_id == interaction_id:
                            if recorded.status != "resolved":
                                raise ValueError("The question is no longer active")
                            return recorded
                raise
            if item.status == "resolved":
                return item
            now = datetime.now(timezone.utc)
            expired = self._expire_absent_question_client(entry, now)
            if item.awaiting_answer and not question_wait_is_live(entry.question_heartbeat_at, now):
                item.status = "interrupted"
                self._store_question_turn(chat, entry)
                await session.commit()
                raise ValueError("The question's execution was interrupted")
            try:
                if not item.awaiting_answer:
                    raise ValueError("The question is no longer active")
                resolved = resolve_question_response(item, response, account_group_decision)
            except ValueError:
                if expired:
                    self._store_question_turn(chat, entry)
                    await session.commit()
                raise
            if preflight_only:
                entry.question_client_seen_at = datetime.now(timezone.utc)
                self._store_question_turn(chat, entry)
                await session.commit()
                return item
            entry.question_interactions = [
                resolved if prior.interaction_id == interaction_id else prior for prior in entry.question_interactions
            ]
            self._store_question_turn(chat, entry)
            await session.commit()
            return resolved

    @db_operation("record_copilot_account_group_submission")
    async def record_ember_account_group_submission(
        self, organization_id: str, chat_id: str, interaction_id: str, workflow_run_group_id: str
    ) -> None:
        async with self.Session() as session:
            chat = await self._locked_question_chat(session, organization_id, chat_id)
            entry, item = self._question_in_pending(chat, interaction_id)
            if item.account_group_review is None:
                raise ValueError("This question has no account review")
            item.account_group_review.workflow_run_group_id = workflow_run_group_id
            self._store_question_turn(chat, entry)
            await session.commit()

    @db_operation("record_copilot_single_run")
    async def record_ember_single_run(
        self, organization_id: str, chat_id: str, interaction_id: str, workflow_run_id: str
    ) -> None:
        async with self.Session() as session:
            chat = await self._locked_question_chat(session, organization_id, chat_id)
            entry, item = self._question_in_pending(chat, interaction_id)
            if item.account_group_review is None or not item.account_group_review.single_run:
                raise ValueError("This question has no single-run review")
            item.account_group_review.workflow_run_id = workflow_run_id
            self._store_question_turn(chat, entry)
            await session.commit()

    @db_operation("record_copilot_single_run_save")
    async def record_ember_single_run_save(
        self,
        organization_id: str,
        chat_id: str,
        interaction_id: str,
        *,
        saved_workflow_id: str,
        saved_version: int,
        run_started: bool | None = None,
        rollback_workflow: dict[str, Any] | None = None,
        rollback_requested_by: str | None = None,
    ) -> None:
        async with self.Session() as session:
            chat = await self._locked_question_chat(session, organization_id, chat_id)
            try:
                entry, item = self._question_in_pending(chat, interaction_id)
            except NotFoundError:
                # The turn ended while the shielded save ran; the version exists, so the saved history records it.
                saved = await self._saved_history_questions(session, organization_id, chat_id, interaction_id)
                for item in saved:
                    if item.account_group_review is None or not item.account_group_review.saves_draft:
                        raise ValueError("This question has no draft-saving single-run review")
                    item.account_group_review.saved_workflow_id = saved_workflow_id
                    item.account_group_review.saved_version = saved_version
                    item.account_group_review.run_started = run_started
                if not saved:
                    raise
                await self._patch_narrative_questions(session, organization_id, chat_id, saved)
                await session.commit()
                return
            review = item.account_group_review
            if review is None or not review.saves_draft:
                raise ValueError("This question has no draft-saving single-run review")
            review.saved_workflow_id = saved_workflow_id
            review.saved_version = saved_version
            review.run_started = run_started
            if rollback_workflow is not None:
                # An interrupted turn rolls back to the saved version, and a write before the save has nothing to undo.
                entry.pre_turn_workflow = rollback_workflow
                entry.pre_turn_requested_by = rollback_requested_by
                entry.canonical_write_fingerprint = None
            self._store_question_turn(chat, entry)
            await session.commit()

    @db_operation("record_copilot_draft_acceptance")
    async def record_ember_draft_acceptance(
        self,
        organization_id: str,
        chat_id: str,
        *,
        owner_turn_id: str,
        revision: int,
        workflow_id: str,
        version: int,
        modified_at: datetime,
        tested_workflow_run_id: str | None,
    ) -> None:
        async with self.Session() as session:
            chat = await self._locked_question_chat(session, organization_id, chat_id)
            stored = (
                EmberAcceptedTestedRun.model_validate(chat.accepted_tested_run)
                if chat.accepted_tested_run is not None
                else None
            )
            # A slower Accept of an older version must not replace the receipt of a newer one.
            if stored is None or stored.modified_at <= modified_at:
                chat.accepted_tested_run = EmberAcceptedTestedRun(
                    workflow_id=workflow_id, modified_at=modified_at, workflow_run_id=tested_workflow_run_id
                ).model_dump(mode="json")
            for raw in list((chat.pending_turns or {}).values()):
                entry = EmberPendingTurn.model_validate(raw)
                stamped = False
                for item in entry.question_interactions:
                    review = item.account_group_review
                    if (
                        review is None
                        or not review.saves_draft
                        or (review.proposal_owner_turn_id, review.proposal_revision) != (owner_turn_id, revision)
                        or (review.decision is not None and not review.decision.approved)
                        or review.saved_workflow_id is not None
                        or review.workflow_run_id is not None
                    ):
                        continue
                    review.accepted_workflow_id = workflow_id
                    review.accepted_version = version
                    review.accepted_modified_at = modified_at
                    stamped = True
                if stamped:
                    self._store_question_turn(chat, entry)
            await session.commit()

    @db_operation("list_ember_created_spreadsheets")
    async def list_ember_created_spreadsheets(
        self, organization_id: str, chat_id: str
    ) -> list[EmberCreatedSpreadsheet]:
        async with self.Session() as session:
            stored = await session.scalar(
                select(EmberChatModel.created_spreadsheets)
                .where(EmberChatModel.organization_id == organization_id)
                .where(EmberChatModel.ember_chat_id == chat_id)
            )
        return [EmberCreatedSpreadsheet.model_validate(entry) for entry in stored or []]

    @db_operation("claim_ember_spreadsheet_create")
    async def claim_ember_spreadsheet_create(
        self, organization_id: str, chat_id: str, title: str, connection_id: str
    ) -> EmberCreatedSpreadsheet | None:
        """Return the chat's entry for this title and account, or record an in-flight claim for it and return None."""
        async with self.Session() as session:
            chat = await self._locked_question_chat(session, organization_id, chat_id)
            entries = [EmberCreatedSpreadsheet.model_validate(entry) for entry in chat.created_spreadsheets or []]
            existing = next(
                (entry for entry in entries if (entry.title, entry.connection_id) == (title, connection_id)), None
            )
            if existing is None:
                claim = EmberCreatedSpreadsheet(title=title, connection_id=connection_id)
                chat.created_spreadsheets = [entry.model_dump() for entry in [*entries, claim]]
                await session.commit()
            return existing

    @db_operation("settle_ember_spreadsheet_create")
    async def settle_ember_spreadsheet_create(
        self,
        organization_id: str,
        chat_id: str,
        title: str,
        connection_id: str,
        created: EmberCreatedSpreadsheet | None,
    ) -> None:
        """Replace the claim with the created sheet, or drop it when Google refused the create."""
        async with self.Session() as session:
            chat = await self._locked_question_chat(session, organization_id, chat_id)
            entries = [
                entry
                for entry in (EmberCreatedSpreadsheet.model_validate(raw) for raw in chat.created_spreadsheets or [])
                if (entry.title, entry.connection_id) != (title, connection_id)
            ]
            chat.created_spreadsheets = [entry.model_dump() for entry in [*entries, *([created] if created else [])]]
            await session.commit()

    @db_operation("unlink_copilot_single_run")
    async def unlink_ember_single_run(
        self, organization_id: str, chat_id: str, interaction_id: str, workflow_run_id: str
    ) -> None:
        async with self.Session() as session:
            chat = await self._locked_question_chat(session, organization_id, chat_id)
            try:
                entry, item = self._question_in_pending(chat, interaction_id)
            except NotFoundError:
                # The turn ended after the link was written, and turn end copied the link into the saved history.
                linked = [
                    item
                    for item in await self._saved_history_questions(session, organization_id, chat_id, interaction_id)
                    if item.account_group_review is not None
                    and item.account_group_review.workflow_run_id == workflow_run_id
                ]
                for item in linked:
                    if item.account_group_review is not None:
                        item.account_group_review.workflow_run_id = None
                if linked:
                    await self._patch_narrative_questions(session, organization_id, chat_id, linked)
                    await session.commit()
                return
            review = item.account_group_review
            if review is None or review.workflow_run_id != workflow_run_id:
                return
            review.workflow_run_id = None
            self._store_question_turn(chat, entry)
            await session.commit()

    @db_operation("claim_copilot_credential_deletion")
    async def claim_ember_credential_deletion(
        self,
        organization_id: str,
        chat_id: str,
        interaction_id: str,
        approved_ids: list[str],
        confirmed_by: str | None,
    ) -> QuestionInteraction:
        return await self._claim_question(
            organization_id,
            chat_id,
            interaction_id,
            lambda item: claim_credential_deletion(item, approved_ids, confirmed_by),
        )

    @db_operation("claim_ember_workflow_copy")
    async def claim_ember_workflow_copy(
        self, organization_id: str, chat_id: str, interaction_id: str, from_starter: bool
    ) -> QuestionInteraction:
        return await self._claim_question(
            organization_id, chat_id, interaction_id, lambda item: claim_workflow_copy(item, from_starter)
        )

    async def _claim_question(
        self,
        organization_id: str,
        chat_id: str,
        interaction_id: str,
        claim: Callable[[QuestionInteraction], QuestionInteraction],
    ) -> QuestionInteraction:
        async with self.Session() as session:
            chat = await self._locked_question_chat(session, organization_id, chat_id)
            entry, item = self._question_in_pending(chat, interaction_id)
            now = datetime.now(timezone.utc)
            expired = self._expire_absent_question_client(entry, now)
            if item.awaiting_answer and not question_wait_is_live(entry.question_heartbeat_at, now):
                item.status = "interrupted"
                self._store_question_turn(chat, entry)
                await session.commit()
                raise ValueError("The question's execution was interrupted")
            try:
                claimed = claim(item)
            except ValueError:
                if expired:
                    self._store_question_turn(chat, entry)
                    await session.commit()
                raise
            entry.question_interactions = [
                claimed if prior.interaction_id == interaction_id else prior for prior in entry.question_interactions
            ]
            self._store_question_turn(chat, entry)
            await session.commit()
            return claimed

    @db_operation("record_copilot_credential_deletion")
    async def record_ember_credential_deletion(
        self, organization_id: str, chat_id: str, interaction_id: str, outcomes: list[CredentialDeleteOutcome]
    ) -> QuestionInteraction:
        """Resolve a claimed deletion with its outcomes, in the pending turn or, once that turn ended, its row."""
        return await self._settle_question_claim(
            organization_id, chat_id, interaction_id, lambda item: finish_credential_deletion(item, outcomes)
        )

    @db_operation("fail_copilot_credential_deletion")
    async def fail_ember_credential_deletion(
        self, organization_id: str, chat_id: str, interaction_id: str
    ) -> QuestionInteraction:
        return await self._settle_question_claim(organization_id, chat_id, interaction_id, settle_unrecorded_claim)

    @db_operation("record_ember_workflow_copy")
    async def record_ember_workflow_copy(
        self,
        organization_id: str,
        chat_id: str,
        interaction_id: str,
        *,
        copy_workflow_permanent_id: str | None = None,
        failure: str | None = None,
    ) -> QuestionInteraction:
        return await self._settle_question_claim(
            organization_id,
            chat_id,
            interaction_id,
            lambda item: finish_workflow_copy(
                item, copy_workflow_permanent_id=copy_workflow_permanent_id, failure=failure
            ),
        )

    @db_operation("expire_copilot_credential_deletion_leases")
    async def expire_ember_question_claims(
        self, organization_id: str, chat_id: str, interactions: list[QuestionInteraction]
    ) -> list[QuestionInteraction]:
        now = datetime.now(timezone.utc)
        expired = [item.interaction_id for item in interactions if question_claim_lease_expired(item, now)]
        if not expired:
            return interactions
        LOG.warning("ember_question_claim_lease_expired", interaction_ids=expired)
        settled = {
            interaction_id: await self._settle_question_claim(
                organization_id, chat_id, interaction_id, settle_unrecorded_claim
            )
            for interaction_id in expired
        }
        return [settled.get(item.interaction_id, item) for item in interactions]

    async def _settle_question_claim(
        self,
        organization_id: str,
        chat_id: str,
        interaction_id: str,
        settle: Callable[[QuestionInteraction], QuestionInteraction],
    ) -> QuestionInteraction:
        async with self.Session() as session:
            chat = await self._locked_question_chat(session, organization_id, chat_id)
            try:
                entry, item = self._question_in_pending(chat, interaction_id)
            except NotFoundError:
                entry = None
                stored = await self._narrative_question(session, organization_id, chat_id, interaction_id)
                if stored is None:
                    raise
                item = stored
            if item.status != "pending":
                LOG.warning("ember_question_claim_settled_after_resolution", interaction_id=interaction_id)
                return item
            resolved = settle(item)
            if entry is not None:
                entry.question_interactions = [
                    resolved if prior.interaction_id == interaction_id else prior
                    for prior in entry.question_interactions
                ]
                self._store_question_turn(chat, entry)
            await self._patch_narrative_questions(session, organization_id, chat_id, [resolved])
            await session.commit()
            return resolved

    @db_operation("get_copilot_history_question")
    async def get_ember_history_question(
        self, organization_id: str, chat_id: str, interaction_id: str
    ) -> QuestionInteraction | None:
        async with self.Session() as session:
            return await self._narrative_question(session, organization_id, chat_id, interaction_id)

    @staticmethod
    async def _narrative_question(
        session: AsyncSession, organization_id: str, chat_id: str, interaction_id: str
    ) -> QuestionInteraction | None:
        payloads = await session.scalars(
            select(EmberChatMessageModel.narrative_payload)
            .where(EmberChatMessageModel.organization_id == organization_id)
            .where(EmberChatMessageModel.ember_chat_id == chat_id)
        )
        for payload in payloads:
            for raw in (payload or {}).get("questionInteractions", []):
                if raw.get("interaction_id") == interaction_id:
                    return QuestionInteraction.model_validate(raw)
        return None

    @staticmethod
    async def _patch_narrative_questions(
        session: AsyncSession, organization_id: str, chat_id: str, interactions: list[QuestionInteraction]
    ) -> None:
        by_id = {item.interaction_id: item.model_dump(mode="json") for item in interactions}
        messages = await session.scalars(
            select(EmberChatMessageModel)
            .where(EmberChatMessageModel.organization_id == organization_id)
            .where(EmberChatMessageModel.ember_chat_id == chat_id)
            .where(EmberChatMessageModel.narrative_payload.is_not(None))
            .options(
                load_only(
                    EmberChatMessageModel.ember_chat_message_id,
                    EmberChatMessageModel.narrative_payload,
                )
            )
        )
        for message in messages:
            payload: dict[str, Any] = dict(message.narrative_payload or {})
            questions: list[dict[str, Any]] = payload.get("questionInteractions", [])
            if any(raw.get("interaction_id") in by_id for raw in questions):
                payload["questionInteractions"] = [by_id.get(raw["interaction_id"], raw) for raw in questions]
                message.narrative_payload = payload

    @db_operation("interrupt_copilot_question")
    async def interrupt_ember_question(
        self, organization_id: str, chat_id: str, interaction_id: str, *, stale_only: bool = False
    ) -> QuestionInteraction | None:
        async with self.Session() as session:
            chat = await self._locked_question_chat(session, organization_id, chat_id)
            try:
                entry, item = self._question_in_pending(chat, interaction_id)
            except NotFoundError:
                return None
            now = datetime.now(timezone.utc)
            changed = self._expire_question_claims(entry, now)
            item = self._question_in_entry(entry, interaction_id)
            if item.awaiting_answer and not (stale_only and question_wait_is_live(entry.question_heartbeat_at, now)):
                item.status = "interrupted"
                changed = True
            if changed:
                self._store_question_turn(chat, entry)
                await session.commit()
            return item

    @db_operation("cancel_copilot_questions")
    async def cancel_ember_questions(self, organization_id: str, chat_id: str, cancel_token: str) -> bool:
        async with self.Session() as session:
            chat = await self._locked_question_chat(session, organization_id, chat_id)
            changed = False
            for raw in list((chat.pending_turns or {}).values()):
                entry = EmberPendingTurn.model_validate(raw)
                if entry.cancel_token != cancel_token:
                    continue
                self._expire_question_claims(entry, datetime.now(timezone.utc))
                for item in entry.question_interactions:
                    if item.awaiting_answer:
                        item.status = "cancelled"
                        changed = True
                self._store_question_turn(chat, entry)
            await session.commit()
            return changed

    @db_operation("record_copilot_steer_message", expected_errors=(ValueError,))
    async def record_ember_steer_message(
        self,
        organization_id: str,
        chat_id: str,
        cancel_token: str,
        steer_id: str,
        steer: EmberSteerMessage | None = None,
        *,
        authorized_turn: tuple[str, str | None] | None = None,
    ) -> tuple[EmberPendingTurn, EmberSteerMessage | None]:
        """Validate the running turn before external screening (``steer`` None), then recheck and record.

        Return the turn observed under the row lock with its message. Before writing, recheck the
        identity authorized by the caller, including on an idempotent retry after screening.
        """
        async with self.Session() as session:
            chat = await self._locked_question_chat(session, organization_id, chat_id)
            entry = next(
                (
                    candidate
                    for candidate in map(EmberPendingTurn.model_validate, (chat.pending_turns or {}).values())
                    if candidate.cancel_token == cancel_token and candidate.recovering_at is None
                ),
                None,
            )
            if entry is None:
                raise ValueError("The Copilot turn has ended")
            if steer is not None and authorized_turn != (entry.turn_id, entry.starter_user_id):
                raise ValueError("The Copilot turn has changed")
            existing = next((item for item in entry.steer_messages if item.steer_id == steer_id), None)
            if existing is not None:
                return entry, existing
            if steer is None:
                return entry, None
            if len(entry.steer_messages) >= MAX_STEER_MESSAGES_PER_TURN:
                raise ValueError("This Copilot turn cannot take more messages")
            entry.steer_messages.append(steer)
            entry.steer_messages.sort(key=lambda item: item.created_at)
            self._store_question_turn(chat, entry)
            await session.commit()
            return entry, steer

    @db_operation("undelivered_copilot_steer_ids")
    async def undelivered_ember_steer_ids(self, organization_id: str, chat_id: str, turn_id: str) -> set[str]:
        async with self.Session() as session:
            pending_turns = (
                await session.scalars(
                    select(EmberChatModel.pending_turns)
                    .where(EmberChatModel.organization_id == organization_id)
                    .where(EmberChatModel.ember_chat_id == chat_id)
                )
            ).first()
        raw = (pending_turns or {}).get(turn_id)
        if raw is None:
            return set()
        entry = EmberPendingTurn.model_validate(raw)
        return {item.steer_id for item in entry.steer_messages if item.delivered_at is None}

    @db_operation("take_copilot_steer_messages")
    async def take_ember_steer_messages(
        self, organization_id: str, chat_id: str, turn_id: str
    ) -> list[EmberSteerMessage]:
        async with self.Session() as session:
            chat = await self._locked_question_chat(session, organization_id, chat_id)
            raw = (chat.pending_turns or {}).get(turn_id)
            if raw is None:
                return []
            entry = EmberPendingTurn.model_validate(raw)
            undelivered = [item for item in entry.steer_messages if item.delivered_at is None]
            if not undelivered:
                return []
            delivered_at = datetime.now(timezone.utc)
            for item in undelivered:
                item.delivered_at = delivered_at
            self._store_question_turn(chat, entry)
            await session.commit()
            return undelivered

    @db_operation("claim_pending_copilot_turn")
    async def claim_pending_ember_turn(
        self,
        organization_id: str,
        workflow_copilot_chat_id: str,
        turn_id: str,
        claim_before: datetime,
    ) -> Literal["claimed", "recovering", "refused"]:
        """Stamp ``recovering_at`` on one pending turn; "recovering" means another reader's stamp is newer than
        ``claim_before``. An older stamp, such as one a crashed recovery left behind, is reclaimed."""
        async with self.Session() as session:
            chat = (
                await session.scalars(
                    select(EmberChatModel)
                    .where(EmberChatModel.organization_id == organization_id)
                    .where(EmberChatModel.ember_chat_id == workflow_copilot_chat_id)
                    .with_for_update()
                )
            ).first()
            if chat is None:
                return "refused"
            pending = dict(chat.pending_turns or {})
            entry = pending.get(turn_id)
            if not isinstance(entry, dict):
                return "refused"
            question_turn = EmberPendingTurn.model_validate(entry)
            if any(item.status == "pending" for item in question_turn.question_interactions) and question_wait_is_live(
                question_turn.question_heartbeat_at, datetime.now(timezone.utc)
            ):
                return "refused"
            if any(
                item.last_activity_at is not None and item.last_activity_at > claim_before
                for item in question_turn.question_interactions
            ):
                return "refused"
            recovering_at = _parse_pending_turn_timestamp(entry.get("recovering_at"))
            if recovering_at is not None and recovering_at > claim_before:
                return "recovering"
            if await _turn_finalisation_held(session, _turn_finalisation_lock_key(workflow_copilot_chat_id, turn_id)):
                return "refused"
            credential_resumed_at = _parse_pending_turn_timestamp(entry.get("credential_resumed_at"))
            if credential_resumed_at is not None and credential_resumed_at > claim_before:
                return "refused"
            pending[turn_id] = {**entry, "recovering_at": datetime.now(timezone.utc).isoformat()}
            chat.pending_turns = pending
            await session.commit()
            return "claimed"

    @db_operation("record_pending_copilot_turn_credential_resume")
    async def record_pending_ember_turn_credential_resume(
        self,
        organization_id: str,
        workflow_copilot_chat_id: str,
        turn_id: str,
    ) -> None:
        async with self.Session() as session:
            chat = (
                await session.scalars(
                    select(EmberChatModel)
                    .where(EmberChatModel.organization_id == organization_id)
                    .where(EmberChatModel.ember_chat_id == workflow_copilot_chat_id)
                    .with_for_update()
                )
            ).first()
            if chat is None:
                return
            pending = dict(chat.pending_turns or {})
            entry = pending.get(turn_id)
            if not isinstance(entry, dict):
                return
            pending[turn_id] = {**entry, "credential_resumed_at": datetime.now(timezone.utc).isoformat()}
            chat.pending_turns = pending
            await session.commit()

    @db_operation("claim_pending_copilot_turn_for_finalisation")
    async def claim_pending_ember_turn_for_finalisation(
        self,
        organization_id: str,
        workflow_copilot_chat_id: str,
        turn_id: str,
    ) -> Literal["claimed", "reconciling", "no_marker"]:
        """ "claimed" means the live handler owns the turn and "reconciling" that reconcile does. Call it inside
        ``hold_copilot_turn_finalisation``: reconcile cannot claim a turn while that lock is held."""
        async with self.Session() as session:
            chat = (
                await session.scalars(
                    select(EmberChatModel)
                    .where(EmberChatModel.organization_id == organization_id)
                    .where(EmberChatModel.ember_chat_id == workflow_copilot_chat_id)
                    .with_for_update()
                )
            ).first()
            if chat is None:
                return "no_marker"
            entry = (chat.pending_turns or {}).get(turn_id)
            if not isinstance(entry, dict):
                return "no_marker"
            return "reconciling" if entry.get("recovering_at") is not None else "claimed"

    @asynccontextmanager
    async def hold_ember_turn_finalisation(self, workflow_copilot_chat_id: str, turn_id: str) -> AsyncIterator[None]:
        """Keep reconcile off this turn while the live handler writes its outcome. The lock lives on this
        transaction's connection, so a dead process releases it and a stalled live one keeps it."""
        if self._db_engine is None:
            raise RuntimeError("Copilot turn finalisation locking requires a database engine")
        key = _turn_finalisation_lock_key(workflow_copilot_chat_id, turn_id)
        if self._db_engine.dialect.name == "sqlite":
            _SQLITE_FINALISING_TURNS.add(key)
            try:
                yield
            finally:
                _SQLITE_FINALISING_TURNS.discard(key)
            return
        # A raw connection, never the ambient session: the handler's own writes commit on their own.
        async with self._db_engine.connect() as connection, connection.begin():
            await connection.execute(text("SELECT pg_advisory_xact_lock(hashtext(:key))"), {"key": key})
            yield

    @db_operation("clear_pending_copilot_turn")
    async def clear_pending_ember_turn(
        self,
        organization_id: str,
        workflow_copilot_chat_id: str,
        turn_id: str,
    ) -> None:
        async with self.Session() as session:
            chat = (
                await session.scalars(
                    select(EmberChatModel)
                    .where(EmberChatModel.organization_id == organization_id)
                    .where(EmberChatModel.ember_chat_id == workflow_copilot_chat_id)
                    .with_for_update()
                )
            ).first()
            if chat is None:
                return
            pending = dict(chat.pending_turns or {})
            popped = pending.pop(turn_id, None)
            if popped is None:
                return
            chat.pending_turns = pending
            entry = EmberPendingTurn.model_validate(popped)
            if entry.request_browser_allocations is not None:
                terminal = (
                    await session.scalars(
                        select(EmberChatMessageModel)
                        .where(EmberChatMessageModel.organization_id == organization_id)
                        .where(EmberChatMessageModel.ember_chat_id == workflow_copilot_chat_id)
                        .where(EmberChatMessageModel.sender == EmberChatSender.AI)
                        .where(EmberChatMessageModel.turn_outcome["copilot_turn_id"].as_string() == turn_id)
                        .with_for_update()
                    )
                ).one_or_none()
                if terminal is None or not isinstance(terminal.turn_outcome, dict):
                    raise ValueError("Copilot allocation receipt has no terminal row")
                terminal.turn_outcome = {
                    **terminal.turn_outcome,
                    "request_browser_allocations": entry.request_browser_allocations.model_dump(mode="json"),
                }
            # The turn's row was written from an earlier read, so a question claimed then may have resolved since, and
            # a single run may have been linked or unlinked since.
            claimed = [
                item
                for item in entry.question_interactions
                if item.claimed_at is not None
                or (item.account_group_review is not None and item.account_group_review.single_run)
            ]
            if claimed:
                await self._patch_narrative_questions(session, organization_id, workflow_copilot_chat_id, claimed)
            await session.commit()

    @db_operation("record_copilot_browser_allocation")
    async def record_ember_browser_allocation(
        self,
        organization_id: str,
        workflow_copilot_chat_id: str,
        workflow_permanent_id: str,
        turn_id: str,
        request_cancel_token: str | None,
        allocation_id: str,
        browser_session_id: str | None,
    ) -> None:
        async with self.Session() as session:
            chat = await self._locked_question_chat(session, organization_id, workflow_copilot_chat_id)
            if chat.workflow_permanent_id != workflow_permanent_id:
                raise ValueError("Copilot allocation workflow does not match")
            pending = dict(chat.pending_turns or {})
            raw_entry = pending.get(turn_id)
            message = None
            if isinstance(raw_entry, dict):
                entry = EmberPendingTurn.model_validate(raw_entry)
                if entry.cancel_token != request_cancel_token:
                    raise ValueError("Copilot allocation request does not match")
                receipt = entry.request_browser_allocations
            else:
                if browser_session_id is None:
                    raise ValueError("The Copilot execution has ended")
                message = (
                    await session.scalars(
                        select(EmberChatMessageModel)
                        .where(EmberChatMessageModel.organization_id == organization_id)
                        .where(EmberChatMessageModel.ember_chat_id == workflow_copilot_chat_id)
                        .where(EmberChatMessageModel.sender == EmberChatSender.AI)
                        .where(EmberChatMessageModel.turn_outcome["copilot_turn_id"].as_string() == turn_id)
                        .with_for_update()
                    )
                ).one_or_none()
                if message is None or not isinstance(message.turn_outcome, dict):
                    raise ValueError("Copilot allocation request is unavailable")
                outcome = TurnOutcome.model_validate(message.turn_outcome)
                if outcome.request_cancel_token != request_cancel_token:
                    raise ValueError("Copilot allocation request does not match")
                receipt = outcome.request_browser_allocations
            if receipt is None:
                if browser_session_id is not None:
                    raise ValueError("Copilot allocation has no recorded intent")
                receipt = EmberRequestBrowserAllocations(
                    organization_id=organization_id,
                    workflow_permanent_id=workflow_permanent_id,
                    workflow_copilot_chat_id=workflow_copilot_chat_id,
                    turn_id=turn_id,
                    request_cancel_token=request_cancel_token,
                )
            if (
                receipt.organization_id != organization_id
                or receipt.workflow_permanent_id != workflow_permanent_id
                or receipt.workflow_copilot_chat_id != workflow_copilot_chat_id
                or receipt.turn_id != turn_id
                or receipt.request_cancel_token != request_cancel_token
            ):
                raise ValueError("Copilot allocation receipt does not match")
            allocations = list(receipt.allocations)
            previous = next((row for row in allocations if row.allocation_id == allocation_id), None)
            truncated = receipt.truncated
            if browser_session_id is None:
                if previous is None:
                    if len(allocations) >= 64:
                        truncated = True
                    else:
                        allocations.append(EmberBrowserAllocation(allocation_id=allocation_id))
            elif previous is None:
                if not truncated:
                    raise ValueError("Copilot allocation has no recorded intent")
            elif previous.browser_session_id not in {None, browser_session_id}:
                raise ValueError("Copilot allocation identity changed")
            else:
                allocations[allocations.index(previous)] = previous.model_copy(
                    update={"browser_session_id": browser_session_id, "created_this_request": True}
                )
            receipt = receipt.model_copy(
                update={
                    "allocations": allocations,
                    "truncated": truncated,
                    "recording_incomplete": truncated or any(row.browser_session_id is None for row in allocations),
                }
            )
            if message is not None:
                message.turn_outcome = {
                    **message.turn_outcome,
                    "request_browser_allocations": receipt.model_dump(mode="json"),
                }
            else:
                if not isinstance(raw_entry, dict):
                    raise ValueError("Copilot allocation request is unavailable")
                pending[turn_id] = {**raw_entry, "request_browser_allocations": receipt.model_dump(mode="json")}
                chat.pending_turns = pending
            await session.commit()

    @db_operation("record_superseded_build_test_run")
    async def record_superseded_build_test_run(
        self,
        organization_id: str,
        workflow_copilot_chat_id: str,
        turn_id: str,
        workflow_run_id: str,
    ) -> None:
        """Record that this turn ended an older build-test run to take the chat's browser.

        Copilot-owned, so the superseded run's own finalizer cannot overwrite it the way it can
        overwrite the reason on the run row.
        """
        async with self.Session() as session:
            chat = (
                await session.scalars(
                    select(EmberChatModel)
                    .where(EmberChatModel.organization_id == organization_id)
                    .where(EmberChatModel.ember_chat_id == workflow_copilot_chat_id)
                    .with_for_update()
                )
            ).first()
            if chat is None:
                return
            pending = dict(chat.pending_turns or {})
            entry = pending.get(turn_id)
            if not isinstance(entry, dict):
                return
            recorded = entry.get("superseded_build_test_run_ids")
            recorded = list(recorded) if isinstance(recorded, list) else []
            if workflow_run_id in recorded:
                return
            recorded.append(workflow_run_id)
            pending[turn_id] = {**entry, "superseded_build_test_run_ids": recorded}
            chat.pending_turns = pending
            await session.commit()

    @db_operation("build_test_run_was_superseded")
    async def build_test_run_was_superseded(
        self,
        organization_id: str,
        workflow_copilot_chat_id: str,
        workflow_run_id: str,
    ) -> bool:
        """Whether any turn of this chat recorded ending that build-test run."""
        async with self.Session() as session:
            chat = (
                await session.scalars(
                    select(EmberChatModel)
                    .where(EmberChatModel.organization_id == organization_id)
                    .where(EmberChatModel.ember_chat_id == workflow_copilot_chat_id)
                )
            ).first()
            if chat is None:
                return False
            for entry in (chat.pending_turns or {}).values():
                if not isinstance(entry, dict):
                    continue
                recorded = entry.get("superseded_build_test_run_ids")
                if isinstance(recorded, list) and workflow_run_id in recorded:
                    return True
            return False

    @db_operation("record_pending_copilot_turn_canonical_write")
    async def record_pending_ember_turn_canonical_write(
        self,
        organization_id: str,
        workflow_copilot_chat_id: str,
        turn_id: str,
        fingerprint: str,
    ) -> None:
        """Stamp what this turn left canonical as, so reconcile can tell its own write from anyone else's."""
        async with self.Session() as session:
            chat = (
                await session.scalars(
                    select(EmberChatModel)
                    .where(EmberChatModel.organization_id == organization_id)
                    .where(EmberChatModel.ember_chat_id == workflow_copilot_chat_id)
                    .with_for_update()
                )
            ).first()
            if chat is None:
                return
            pending = dict(chat.pending_turns or {})
            entry = pending.get(turn_id)
            if not isinstance(entry, dict):
                return
            pending[turn_id] = {**entry, "canonical_write_fingerprint": fingerprint}
            chat.pending_turns = pending
            await session.commit()

    @db_operation("record_pending_copilot_turn_draft", log_errors=False)
    async def record_pending_ember_turn_draft(
        self,
        organization_id: str,
        workflow_copilot_chat_id: str,
        turn_id: str,
        draft: dict[str, Any],
        drafted_at: datetime,
    ) -> None:
        async with self.Session() as session:
            chat = (
                await session.scalars(
                    select(EmberChatModel)
                    .where(EmberChatModel.organization_id == organization_id)
                    .where(EmberChatModel.ember_chat_id == workflow_copilot_chat_id)
                    .with_for_update()
                )
            ).first()
            if chat is None:
                return
            pending = dict(chat.pending_turns or {})
            entry = pending.get(turn_id)
            if not isinstance(entry, dict):
                return
            stored_at = _parse_pending_turn_timestamp(entry.get("latest_draft_at"))
            if stored_at is not None and stored_at >= drafted_at:
                return
            pending[turn_id] = {**entry, "latest_draft": draft, "latest_draft_at": drafted_at.isoformat()}
            chat.pending_turns = pending
            await session.commit()

    @db_operation("replace_workflow_copilot_chat_message")
    async def replace_ember_chat_message(
        self,
        organization_id: str,
        workflow_copilot_chat_message_id: str,
        content: str,
        global_llm_context: str | None,
        turn_outcome: TurnOutcome | None,
        narrative_payload: TurnNarrativePayload | dict[str, Any] | None,
    ) -> EmberChatMessage | None:
        async with self.Session() as session:
            message = (
                await session.scalars(
                    select(EmberChatMessageModel)
                    .where(EmberChatMessageModel.organization_id == organization_id)
                    .where(EmberChatMessageModel.ember_chat_message_id == workflow_copilot_chat_message_id)
                )
            ).first()
            if message is None:
                return None
            message.content = content
            message.global_llm_context = global_llm_context
            message.turn_outcome = turn_outcome.model_dump(mode="json") if turn_outcome else None
            message.narrative_payload = narrative_payload
            await session.commit()
            await session.refresh(message)
            return EmberChatMessage.model_validate(message)

    @db_operation("mark_workflow_copilot_video_attachments_unsafe")
    async def mark_ember_video_attachments_unsafe(
        self,
        organization_id: str,
        workflow_copilot_chat_id: str,
        file_ids: frozenset[str],
    ) -> None:
        if not file_ids:
            return
        async with self.Session() as session:
            messages = (
                await session.scalars(
                    select(EmberChatMessageModel)
                    .where(EmberChatMessageModel.organization_id == organization_id)
                    .where(EmberChatMessageModel.ember_chat_id == workflow_copilot_chat_id)
                    .with_for_update()
                )
            ).all()
            found_file_ids: set[str] = set()
            for message in messages:
                raw_attachments = message.attached_files
                if not isinstance(raw_attachments, list):
                    continue
                updated_attachments: list[Any] = []
                changed = False
                for attachment in raw_attachments:
                    file_id = attachment.get("file_id") if isinstance(attachment, dict) else None
                    if isinstance(file_id, str) and file_id in file_ids:
                        found_file_ids.add(file_id)
                        if attachment.get("video_safety_status") != "unsafe":
                            attachment = {**attachment, "video_safety_status": "unsafe"}
                            changed = True
                    updated_attachments.append(attachment)
                if changed:
                    message.attached_files = updated_attachments
            if found_file_ids != set(file_ids):
                raise NotFoundError("Could not persist every unsafe Copilot video attachment")
            await session.commit()

    @db_operation("mark_workflow_copilot_video_attachments_too_long")
    async def mark_ember_video_attachments_too_long(
        self,
        organization_id: str,
        workflow_copilot_chat_id: str,
        file_ids: frozenset[str],
    ) -> None:
        if not file_ids:
            return
        async with self.Session() as session:
            messages = (
                await session.scalars(
                    select(EmberChatMessageModel)
                    .where(EmberChatMessageModel.organization_id == organization_id)
                    .where(EmberChatMessageModel.ember_chat_id == workflow_copilot_chat_id)
                    .with_for_update()
                )
            ).all()
            found_file_ids: set[str] = set()
            for message in messages:
                raw_attachments = message.attached_files
                if not isinstance(raw_attachments, list):
                    continue
                updated_attachments: list[Any] = []
                changed = False
                for attachment in raw_attachments:
                    file_id = attachment.get("file_id") if isinstance(attachment, dict) else None
                    if isinstance(file_id, str) and file_id in file_ids:
                        found_file_ids.add(file_id)
                        if attachment.get("video_processing_status") != "too_long":
                            attachment = {**attachment, "video_processing_status": "too_long"}
                            changed = True
                    updated_attachments.append(attachment)
                if changed:
                    message.attached_files = updated_attachments
            if found_file_ids != set(file_ids):
                LOG.warning(
                    "Could not persist every overlength Ember video attachment",
                    missing_file_ids=sorted(set(file_ids) - found_file_ids),
                )
            await session.commit()

    @db_operation("persist_workflow_copilot_video_evidence_artifacts")
    async def persist_ember_video_evidence_artifacts(
        self,
        organization_id: str,
        workflow_copilot_chat_id: str,
        artifacts: dict[str, EmberVideoEvidenceArtifact],
    ) -> None:
        if not artifacts:
            return
        async with self.Session() as session:
            messages = (
                await session.scalars(
                    select(EmberChatMessageModel)
                    .where(EmberChatMessageModel.organization_id == organization_id)
                    .where(EmberChatMessageModel.ember_chat_id == workflow_copilot_chat_id)
                    .with_for_update()
                )
            ).all()
            found_file_ids: set[str] = set()
            for message in messages:
                raw_attachments = message.attached_files
                if not isinstance(raw_attachments, list):
                    continue
                updated_attachments: list[Any] = []
                changed = False
                for attachment in raw_attachments:
                    file_id = attachment.get("file_id") if isinstance(attachment, dict) else None
                    if isinstance(file_id, str) and file_id in artifacts:
                        artifact = artifacts[file_id]
                        found_file_ids.add(file_id)
                        serialized = artifact.model_dump(mode="json")
                        if attachment.get("video_evidence") != serialized:
                            attachment = {**attachment, "video_evidence": serialized}
                            changed = True
                    updated_attachments.append(attachment)
                if changed:
                    message.attached_files = updated_attachments
            if found_file_ids != set(artifacts):
                LOG.warning(
                    "Could not persist every Ember video evidence artifact",
                    missing_file_ids=sorted(set(artifacts) - found_file_ids),
                )
            await session.commit()

    @db_operation("get_workflow_copilot_chat_messages", expected_errors=(DatabaseConnectionUnavailableError,))
    async def get_ember_chat_messages(
        self,
        workflow_copilot_chat_id: str,
    ) -> list[EmberChatMessage]:
        async def read(session: AsyncSession) -> list[EmberChatMessage]:
            query = (
                select(EmberChatMessageModel)
                .filter(EmberChatMessageModel.ember_chat_id == workflow_copilot_chat_id)
                # Within one second, ids follow the worker hash and a wrapping 10-bit sequence, not write order.
                .order_by(
                    EmberChatMessageModel.created_at.asc(),
                    EmberChatMessageModel.ember_chat_message_id.asc(),
                )
            )
            messages = (await session.scalars(query)).all()
            return [convert_to_ember_chat_message(message, self.debug_enabled) for message in messages]

        return await read_with_disconnect_recovery(
            self.Session,
            read,
            operation="get_workflow_copilot_chat_messages",
            workflow_copilot_chat_id=workflow_copilot_chat_id,
        )

    @db_operation("get_ended_copilot_turn_ids")
    async def get_ended_ember_turn_ids(
        self, organization_id: str, workflow_copilot_chat_id: str, turn_ids: Collection[str]
    ) -> set[str]:
        if not turn_ids:
            return set()
        async with self.Session() as session:
            return await _ended_ember_turn_ids(session, organization_id, [workflow_copilot_chat_id], turn_ids)

    @db_operation("get_ember_chats_with_pending_turns")
    async def get_ember_chats_with_pending_turns(
        self, organization_id: str, workflow_permanent_id: str
    ) -> list[EmberChat]:
        async with self.Session() as session:
            rows = await session.scalars(
                select(EmberChatModel)
                .where(EmberChatModel.organization_id == organization_id)
                .where(EmberChatModel.workflow_permanent_id == workflow_permanent_id)
            )
            return [EmberChat.model_validate(row) for row in rows if row.pending_turns]

    @db_operation("get_workflow_copilot_chat_by_id")
    async def get_ember_chat_by_id(
        self,
        organization_id: str,
        workflow_copilot_chat_id: str,
    ) -> EmberChat | None:
        async with self.Session() as session:
            query = (
                select(EmberChatModel)
                .filter(EmberChatModel.organization_id == organization_id)
                .filter(EmberChatModel.ember_chat_id == workflow_copilot_chat_id)
                .order_by(EmberChatModel.created_at.desc())
                .limit(1)
            )
            chat = (await session.scalars(query)).first()
            if not chat:
                return None
            return EmberChat.model_validate(chat)

    @db_operation("get_latest_workflow_copilot_chat")
    async def get_latest_ember_chat(
        self,
        organization_id: str,
        workflow_permanent_id: str,
        request_cancel_token: str | None = None,
    ) -> EmberChat | None:
        async with self.Session() as session:
            query = (
                select(EmberChatModel)
                .filter(EmberChatModel.organization_id == organization_id)
                .filter(EmberChatModel.workflow_permanent_id == workflow_permanent_id)
            )
            if request_cancel_token is not None:
                completed_turn = (
                    select(EmberChatMessageModel.ember_chat_message_id)
                    .where(EmberChatMessageModel.ember_chat_id == EmberChatModel.ember_chat_id)
                    .where(EmberChatMessageModel.organization_id == organization_id)
                    .where(
                        EmberChatMessageModel.turn_outcome["request_cancel_token"].as_string() == request_cancel_token
                    )
                    .exists()
                )
                pending_turn = func.jsonb_path_exists(
                    cast(EmberChatModel.pending_turns, JSONB),
                    cast("$.* ? (@.cancel_token == $token)", JSONPATH),
                    func.jsonb_build_object("token", request_cancel_token),
                )
                query = query.filter(or_(pending_turn, completed_turn))
            query = query.order_by(EmberChatModel.created_at.desc()).limit(1)
            chat = (await session.scalars(query)).first()
            if not chat:
                return None
            return EmberChat.model_validate(chat)

    @db_operation("get_workflow_copilot_chats")
    async def get_ember_chats(
        self,
        organization_id: str,
        workflow_permanent_id: str | None = None,
        page: int = 1,
        page_size: int = 20,
        search: str | None = None,
    ) -> list[EmberChatSummary]:
        page = max(page, 1)
        page_size = max(min(page_size, 100), 1)
        folder_filter = await _folder_access_filter(organization_id, EmberChatModel.workflow_permanent_id)
        async with self.Session() as session:
            # Each chat's first message (earliest created_at) is its title source and proves the
            # chat is non-empty; DISTINCT ON keeps one opening row per chat.
            first_message = (
                select(
                    EmberChatMessageModel.ember_chat_id.label("chat_id"),
                    EmberChatMessageModel.content.label("title"),
                )
                .where(EmberChatMessageModel.organization_id == organization_id)
                .distinct(EmberChatMessageModel.ember_chat_id)
                .order_by(
                    EmberChatMessageModel.ember_chat_id,
                    EmberChatMessageModel.created_at.asc(),
                    EmberChatMessageModel.ember_chat_message_id.asc(),
                )
                .subquery()
            )
            # Same rule chat-history uses for its in-flight turn: not being recovered and no outcome recorded yet.
            pending_turn = func.jsonb_path_query(
                cast(EmberChatModel.pending_turns, JSONB), cast("$.*", JSONPATH), type_=JSONB
            ).column_valued("pending_turn")
            answered = (
                select(EmberChatMessageModel.ember_chat_message_id)
                .where(
                    EmberChatMessageModel.ember_chat_id == EmberChatModel.ember_chat_id,
                    cast(EmberChatMessageModel.turn_outcome, JSONB)["copilot_turn_id"].astext
                    == pending_turn["turn_id"].astext,
                )
                .correlate_except(EmberChatMessageModel)
            )
            in_flight = (
                select(pending_turn)
                .where(pending_turn["recovering_at"].astext.is_(None), ~answered.exists())
                .exists()
                .label("in_flight")
            )
            query = (
                select(
                    EmberChatModel,
                    first_message.c.title,
                    func.jsonb_path_query_array(
                        cast(EmberChatModel.pending_turns, JSONB),
                        cast('$.* ? (@.question_interactions[*].status == "pending").question_heartbeat_at', JSONPATH),
                    ).label("question_heartbeats"),
                    in_flight,
                )
                .options(defer(EmberChatModel.pending_turns))
                .join(first_message, first_message.c.chat_id == EmberChatModel.ember_chat_id)
                .where(EmberChatModel.organization_id == organization_id)
            )
            if workflow_permanent_id is not None:
                query = query.where(EmberChatModel.workflow_permanent_id == workflow_permanent_id)
            if folder_filter is not None:
                query = query.where(folder_filter)
            if search and search.strip():
                # Unindexed substring match over each chat's opening message (one row per chat);
                # add a pg_trgm index on content if per-org chat counts grow large.
                escaped = escape_like_term(search.strip())
                query = query.where(first_message.c.title.ilike(f"%{escaped}%", escape="\\"))
            query = query.order_by(EmberChatModel.created_at.desc()).offset((page - 1) * page_size).limit(page_size)
            rows = (await session.execute(query)).all()

            workflow_titles: dict[str, str] = {}
            permanent_ids = {chat.workflow_permanent_id for chat, _, _, _ in rows}
            if permanent_ids:
                title_rows = (
                    await session.execute(
                        select(WorkflowModel.workflow_permanent_id, WorkflowModel.title)
                        .where(WorkflowModel.organization_id == organization_id)
                        .where(WorkflowModel.workflow_permanent_id.in_(permanent_ids))
                        .where(WorkflowModel.deleted_at.is_(None))
                        .order_by(WorkflowModel.created_at.desc())
                    )
                ).all()
                for permanent_id, title in title_rows:
                    workflow_titles.setdefault(permanent_id, title)

            return [
                EmberChatSummary(
                    workflow_copilot_chat_id=chat.ember_chat_id,
                    workflow_permanent_id=chat.workflow_permanent_id,
                    workflow_title=workflow_titles.get(chat.workflow_permanent_id),
                    title=summarize_ember_chat_title(content),
                    created_at=chat.created_at,
                    modified_at=chat.modified_at,
                    awaiting_user_input=any(
                        question_wait_is_live(_parse_pending_turn_timestamp(heartbeat), datetime.now(timezone.utc))
                        for heartbeat in (question_heartbeats or [])
                    ),
                    in_flight=bool(chat_in_flight),
                )
                for chat, content, question_heartbeats, chat_in_flight in rows
            ]

    @db_operation("get_latest_workflow_copilot_completion_criteria_set")
    async def get_latest_ember_completion_criteria_set(
        self,
        organization_id: str,
        workflow_copilot_chat_id: str,
    ) -> EmberCompletionCriteriaSet | NonAdoptableCriteriaSet | None:
        async with self.Session() as session:
            query = (
                select(EmberCompletionCriteriaSetModel)
                .filter(EmberCompletionCriteriaSetModel.organization_id == organization_id)
                .filter(EmberCompletionCriteriaSetModel.ember_chat_id == workflow_copilot_chat_id)
                .order_by(
                    EmberCompletionCriteriaSetModel.goal_epoch.desc(),
                    EmberCompletionCriteriaSetModel.created_at.desc(),
                )
                .limit(1)
            )
            row = (await session.scalars(query)).first()
            if not row:
                return None
            return _decode_completion_criteria_set(row)

    @db_operation("create_workflow_copilot_completion_criteria_set")
    async def create_ember_completion_criteria_set(
        self,
        organization_id: str,
        workflow_copilot_chat_id: str,
        goal_epoch: int,
        criteria: list[dict[str, Any]],
        source_turn_id: str | None = None,
        source_goal_text: str | None = None,
        consecutive_all_no_evidence: int = 0,
        last_fully_satisfied_workflow_yaml: str | None = None,
    ) -> EmberCompletionCriteriaSet:
        async with self.Session() as session:
            new_set = EmberCompletionCriteriaSetModel(
                organization_id=organization_id,
                ember_chat_id=workflow_copilot_chat_id,
                goal_epoch=goal_epoch,
                status="active",
                criteria=criteria,
                source_turn_id=source_turn_id,
                source_goal_text=source_goal_text,
                consecutive_all_no_evidence=consecutive_all_no_evidence,
                tripwire_fired=False,
                last_fully_satisfied_workflow_yaml=last_fully_satisfied_workflow_yaml,
            )
            session.add(new_set)
            await session.commit()
            await session.refresh(new_set)
            return EmberCompletionCriteriaSet.model_validate(new_set)

    @db_operation("supersede_workflow_copilot_completion_criteria_set")
    async def supersede_ember_completion_criteria_set(
        self,
        organization_id: str,
        completion_criteria_set_id: str,
        supersede_reason: str,
        superseded_by_set_id: str | None = None,
    ) -> None:
        async with self.Session() as session:
            row = (
                await session.scalars(
                    select(EmberCompletionCriteriaSetModel)
                    .where(EmberCompletionCriteriaSetModel.organization_id == organization_id)
                    .where(EmberCompletionCriteriaSetModel.completion_criteria_set_id == completion_criteria_set_id)
                )
            ).first()
            if not row:
                return
            row.status = "superseded"
            row.supersede_reason = supersede_reason
            row.superseded_by_set_id = superseded_by_set_id
            row.superseded_at = datetime.now(timezone.utc).replace(tzinfo=None)
            if supersede_reason == "tripwire":
                row.tripwire_fired = True
            await session.commit()

    @db_operation("update_workflow_copilot_completion_criteria_set_state")
    async def update_ember_completion_criteria_set_state(
        self,
        organization_id: str,
        completion_criteria_set_id: str,
        consecutive_all_no_evidence: int | None = None,
        tripwire_fired: bool | None = None,
        last_fully_satisfied_workflow_yaml: str | None = None,
    ) -> None:
        async with self.Session() as session:
            row = (
                await session.scalars(
                    select(EmberCompletionCriteriaSetModel)
                    .where(EmberCompletionCriteriaSetModel.organization_id == organization_id)
                    .where(EmberCompletionCriteriaSetModel.completion_criteria_set_id == completion_criteria_set_id)
                )
            ).first()
            if not row:
                return
            if consecutive_all_no_evidence is not None:
                row.consecutive_all_no_evidence = consecutive_all_no_evidence
            if tripwire_fired is not None:
                row.tripwire_fired = tripwire_fired
            if last_fully_satisfied_workflow_yaml is not None:
                row.last_fully_satisfied_workflow_yaml = last_fully_satisfied_workflow_yaml
            await session.commit()

    @db_operation("get_task_generation_by_prompt_hash")
    async def get_task_generation_by_prompt_hash(
        self,
        organization_id: str,
        user_prompt_hash: str,
        query_window_hours: int = settings.PROMPT_CACHE_WINDOW_HOURS,
    ) -> TaskGeneration | None:
        before_time = datetime.now(timezone.utc) - timedelta(hours=query_window_hours)
        async with self.Session() as session:
            query = (
                select(TaskGenerationModel)
                .filter_by(organization_id=organization_id, user_prompt_hash=user_prompt_hash)
                .filter(TaskGenerationModel.llm.is_not(None))
                .filter(TaskGenerationModel.created_at > before_time)
                .order_by(TaskGenerationModel.created_at.desc())
                .limit(1)
            )
            task_generation = (await session.scalars(query)).first()
            if not task_generation:
                return None
            return TaskGeneration.model_validate(task_generation)

    @traced(name="skyvern.db.create_action")
    @db_operation("create_action")
    async def create_action(self, action: Action) -> Action:
        async with self.Session() as session:
            action_payload = _action_payload_with_run_text_scrubbed(action)
            new_action = ActionModel(
                action_type=action.action_type,
                source_action_id=action.source_action_id,
                organization_id=action.organization_id,
                workflow_run_id=action.workflow_run_id,
                task_id=action.task_id,
                step_id=action.step_id,
                step_order=action.step_order,
                action_order=action.action_order,
                status=action.status,
                reasoning=action_payload["reasoning"],
                intention=action_payload["intention"],
                response=action_payload["response"],
                element_id=action.element_id,
                skyvern_element_hash=action.skyvern_element_hash,
                skyvern_element_data=action_payload["skyvern_element_data"],
                screenshot_artifact_id=action.screenshot_artifact_id,
                action_json=action_payload,
                confidence_float=action.confidence_float,
                started_at=action.started_at,
                finished_at=action.finished_at,
                created_by=action.created_by,
            )
            owner = action.organization_id
            new_action.reasoning = stored_run_copy(action_payload["reasoning"], organization_id=owner)
            new_action.intention = stored_run_copy(new_action.intention, organization_id=owner)
            new_action.response = stored_run_copy(action_payload["response"], organization_id=owner)
            # An element's id can be a selector that quotes the page.
            new_action.element_id = stored_run_copy(action.element_id, organization_id=owner)
            new_action.skyvern_element_data = stored_run_copy(new_action.skyvern_element_data, organization_id=owner)
            new_action.action_json = stored_run_copy(action_payload, organization_id=owner)
            session.add(new_action)
            await session.commit()
            await session.refresh(new_action)
            if new_action.action_json is None:
                remember(action.task_id, new_action.action_id, as_stored_json(action_payload))
            return hydrate_action(new_action)

    @traced(name="skyvern.db.upsert_recorded_action")
    @db_operation("upsert_recorded_action")
    async def upsert_recorded_action(self, action: Action) -> None:
        # Idempotent on action_id: a code block's streamed write (mid-execution, screenshot not yet
        # uploaded) and its end-of-block batch converge on the same row, so the batch backfills the
        # screenshot instead of inserting a duplicate. Isolated from create_action to leave the agent
        # write path untouched.
        action_payload = _action_payload_with_run_text_scrubbed(action)
        values = {
            "action_id": action.action_id,
            "action_type": action.action_type,
            "source_action_id": action.source_action_id,
            "organization_id": action.organization_id,
            "workflow_run_id": action.workflow_run_id,
            "task_id": action.task_id,
            "step_id": action.step_id,
            "step_order": action.step_order,
            "action_order": action.action_order,
            "status": action.status,
            "reasoning": action_payload["reasoning"],
            "intention": action_payload["intention"],
            "response": action_payload["response"],
            "element_id": action.element_id,
            "skyvern_element_hash": action.skyvern_element_hash,
            "skyvern_element_data": action_payload["skyvern_element_data"],
            "screenshot_artifact_id": action.screenshot_artifact_id,
            "action_json": action_payload,
            "confidence_float": action.confidence_float,
            "started_at": action.started_at,
            "finished_at": action.finished_at,
            "created_by": action.created_by,
        }
        owner = action.organization_id
        values["reasoning"] = stored_run_copy(action_payload["reasoning"], organization_id=owner)
        values["intention"] = stored_run_copy(values["intention"], organization_id=owner)
        values["response"] = stored_run_copy(action_payload["response"], organization_id=owner)
        values["element_id"] = stored_run_copy(action.element_id, organization_id=owner)
        values["skyvern_element_data"] = stored_run_copy(values["skyvern_element_data"], organization_id=owner)
        values["action_json"] = stored_run_copy(action_payload, organization_id=owner)
        async with self.Session() as session:
            stmt = pg_insert(ActionModel).values(**values)
            stmt = stmt.on_conflict_do_update(
                index_elements=["action_id"],
                set_={
                    "screenshot_artifact_id": stmt.excluded.screenshot_artifact_id,
                    "action_json": stmt.excluded.action_json,
                    # coalesce: an upsert writer that carries no execution timestamps must
                    # never overwrite real stamps with NULL.
                    "started_at": func.coalesce(stmt.excluded.started_at, ActionModel.started_at),
                    "finished_at": func.coalesce(stmt.excluded.finished_at, ActionModel.finished_at),
                    "modified_at": stmt.excluded.modified_at,
                },
            )
            await session.execute(stmt)
            await session.commit()
        if action.action_id and values["action_json"] is None:
            remember(action.task_id, action.action_id, as_stored_json(action_payload))

    @db_operation("update_action_places")
    async def update_action_places(
        self,
        organization_id: str | None,
        target_boxes: Mapping[str, TargetBox],
        target_screenshot_artifact_id: str,
    ) -> None:
        """Put these actions, by id, on one picture."""
        async with self.Session() as session:
            actions = await session.scalars(
                select(ActionModel)
                .where(ActionModel.action_id.in_(target_boxes))
                .filter_by(organization_id=organization_id)
                .with_for_update()
            )
            for action in actions:
                if action.action_json is not None:
                    action.action_json = {
                        **action.action_json,
                        "target_box": target_boxes[action.action_id].model_dump(),
                        "target_screenshot_artifact_id": target_screenshot_artifact_id,
                    }
            await session.commit()

    @db_operation("update_action_reasoning")
    async def update_action_reasoning(
        self,
        organization_id: str,
        action_id: str,
        reasoning: str,
    ) -> Action:
        # Column-only: hydrate_action lets a non-null action_json value win, so this is visible to a
        # hydrated read only because the rows it targets are recorded without a reasoning.
        async with self.Session() as session:
            action = (
                await session.scalars(
                    select(ActionModel).filter_by(action_id=action_id).filter_by(organization_id=organization_id)
                )
            ).first()
            if action:
                action.reasoning = scrub_run_text(
                    stored_run_copy(reasoning, organization_id=organization_id), action.workflow_run_id
                )
                await session.commit()
                await session.refresh(action)
                return Action.model_validate(action)
            raise NotFoundError(f"Action {action_id}")

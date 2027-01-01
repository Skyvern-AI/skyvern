import copy
import hashlib
import hmac
import json
import typing
from collections.abc import Iterable
from datetime import datetime
from typing import Any

import pydantic
import structlog

# Imported eagerly: `pydantic.json` loads this lazily, and a first load under freezegun keys its encoders on the fake
# datetime class, so real datetimes stop serializing for the rest of the process.
from pydantic.deprecated.json import pydantic_encoder
from sqlalchemy import Column, ColumnElement, Table, func, inspect, or_
from sqlalchemy.engine import Row

from skyvern.constants import SCRUBBED_VALUE
from skyvern.forge.sdk.artifact.models import Artifact, ArtifactType
from skyvern.forge.sdk.core.organization_age_cache import remember_organization_created_at
from skyvern.forge.sdk.db.enums import OrganizationAuthTokenType, WorkflowRunTriggerType
from skyvern.forge.sdk.db.id import OUTPUT_PARAMETER_PREFIX
from skyvern.forge.sdk.db.models import (
    ActionModel,
    ArtifactModel,
    AWSSecretParameterModel,
    BitwardenLoginCredentialParameterModel,
    BitwardenSensitiveInformationParameterModel,
    EmberChatMessageModel,
    OrganizationAuthTokenModel,
    OrganizationModel,
    OutputParameterModel,
    ScriptBlockModel,
    ScriptFileModel,
    ScriptModel,
    StepModel,
    TaskModel,
    TaskV2Model,
    WorkflowModel,
    WorkflowParameterModel,
    WorkflowRunBlockModel,
    WorkflowRunModel,
    WorkflowRunOutputParameterModel,
    WorkflowRunParameterModel,
    WorkflowScheduleModel,
)
from skyvern.forge.sdk.db.unstored_run_texts import recall
from skyvern.forge.sdk.ember.context import TurnNarrativePayload
from skyvern.forge.sdk.encrypt import encryptor
from skyvern.forge.sdk.encrypt.base import EncryptMethod, TokenDecryptionError
from skyvern.forge.sdk.models import Step, StepStatus
from skyvern.forge.sdk.schemas.ember import EmberAttachedFile
from skyvern.forge.sdk.schemas.ember import EmberChatMessage as EmberChatMessageSchema
from skyvern.forge.sdk.schemas.ember import EmberMessageFeedback
from skyvern.forge.sdk.schemas.ember_turn_outcome import TurnOutcome
from skyvern.forge.sdk.schemas.har_evidence import without_final_har_user_match
from skyvern.forge.sdk.schemas.organizations import (
    AzureClientSecretCredential,
    AzureOrganizationAuthToken,
    BitwardenCredential,
    BitwardenOrganizationAuthToken,
    Organization,
    OrganizationAuthToken,
    TwilioCredential,
    TwilioOrganizationAuthToken,
)
from skyvern.forge.sdk.schemas.task_v2 import TaskV2
from skyvern.forge.sdk.schemas.tasks import Task, TaskStatus
from skyvern.forge.sdk.schemas.workflow_runs import AgentStepToolCall, WorkflowRunBlock
from skyvern.forge.sdk.schemas.workflow_schedules import WorkflowSchedule
from skyvern.forge.sdk.workflow import response_value_caps
from skyvern.forge.sdk.workflow.constants import OUTPUT_PARAMETER_MAX_VALUE_BYTES
from skyvern.forge.sdk.workflow.models.parameter import (
    AWSSecretParameter,
    BitwardenLoginCredentialParameter,
    BitwardenSensitiveInformationParameter,
    OutputParameter,
    ParameterType,
    WorkflowParameter,
    WorkflowParameterSensitivity,
    WorkflowParameterType,
)
from skyvern.forge.sdk.workflow.models.workflow import (
    Workflow,
    WorkflowDefinition,
    WorkflowRun,
    WorkflowRunOutputParameter,
    WorkflowRunParameter,
    WorkflowRunStatus,
    WorkflowStatus,
)
from skyvern.forge.sdk.workflow.response_value_caps import (
    capped_extracted_information,
    collect_extracted_information,
    precomputed_capped_value,
)
from skyvern.schemas.browser_settings import BrowserSettingsReceipt, BrowserSettingsStatus
from skyvern.schemas.proxy_pinning import redact_proxy_location
from skyvern.schemas.runs import GeoTarget, ProxyLocation, ProxyLocationInput, ScriptRunResponse, read_browser_type
from skyvern.schemas.scripts import Script, ScriptBlock, ScriptFile
from skyvern.schemas.workflows import BlockStatus, BlockType
from skyvern.webeye.actions.actions import (
    ACTION_TYPE_TO_CLASS,
    Action,
)

LOG = structlog.get_logger()

_MODEL_TIMESTAMP_FIELDS = frozenset({"started_at", "finished_at", "created_at", "modified_at"})
_NARRATIVE_PAYLOAD_ADAPTER: pydantic.TypeAdapter[TurnNarrativePayload] = pydantic.TypeAdapter(TurnNarrativePayload)


def summarize_ember_chat_title(content: str, max_length: int = 120) -> str:
    # Collapse the opening message to one line so multi-line prompts read cleanly in the history dropdown.
    collapsed = " ".join(content.split())
    if len(collapsed) <= max_length:
        return collapsed
    return collapsed[: max_length - 1].rstrip() + "…"


def escape_like_term(term: str) -> str:
    # Escape SQL LIKE metacharacters so user input matches literally; pair with ilike(escape="\\").
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def browser_settings_receipt_replaceable(column: Column[Any], receipt: BrowserSettingsReceipt) -> ColumnElement[bool]:
    """A recorded verified, mismatch or unapplied receipt is final; only a measured result may replace unknown."""
    if receipt.status not in (BrowserSettingsStatus.verified, BrowserSettingsStatus.mismatch):
        return column.is_(None)
    return or_(column.is_(None), column["status"].as_string() == BrowserSettingsStatus.unknown.value)


def _safe_trigger_type(raw: str | None) -> WorkflowRunTriggerType | None:
    if not raw:
        return None
    try:
        return WorkflowRunTriggerType(raw)
    except ValueError:
        LOG.warning("Unknown trigger_type in DB, defaulting to None", trigger_type=raw)
        return None


def _safe_error(exc: Exception) -> object:
    """A parse failure described without its input. Pydantic puts the offending value in the
    message - for a missing field that is the whole object - so the rendered text of a
    ValidationError carries whatever the caller stored."""
    if isinstance(exc, pydantic.ValidationError):
        # msg is input-derived too - a custom validator embeds the offending value in its text -
        # so only the fixed error type and the field location are safe to emit.
        return [(err["type"], err["loc"]) for err in exc.errors(include_input=False, include_url=False)]
    if isinstance(exc, json.JSONDecodeError):
        return f"{type(exc).__name__}: {exc.msg} at {exc.pos}"
    return type(exc).__name__


def deserialize_proxy_location(
    value: str | None,
    *,
    raise_on_invalid_geo_target: bool = False,
) -> ProxyLocationInput:
    """
    Deserialize proxy_location from database storage.

    Handles:
    - None -> None
    - ProxyLocation enum string (e.g., "RESIDENTIAL") -> ProxyLocation enum
    - JSON string with country key (e.g., '{"country": "US", ...}') -> GeoTarget object
    - JSON string with url key (e.g., '{"url": "http://..."}') -> dict (custom proxy URL)
    """
    if value is None:
        return None

    value = value.strip()
    result: ProxyLocationInput = None

    # Try to parse as JSON first (for GeoTarget or custom proxy URL dict)
    if value.startswith("{"):
        try:
            data = json.loads(value)
            if not isinstance(data, dict):
                raise ValueError("proxy_location JSON must be an object")

            # Custom proxy URL dict: {"url": "http://..."} for self-hosted deployments.
            if "url" in data and "country" not in data:
                LOG.info("Deserialized proxy_location as custom proxy URL dict")
                return data

            # Handle malformed subdivision (e.g., boolean instead of string)
            subdivision = data.get("subdivision")
            if subdivision is not None and not isinstance(subdivision, str):
                LOG.warning(
                    "Malformed subdivision in proxy_location",
                    db_value=redact_proxy_location(value),
                    subdivision=redact_proxy_location(subdivision),
                )
                data["subdivision"] = None
            return GeoTarget.model_validate(data)
        except (json.JSONDecodeError, ValueError) as e:
            if raise_on_invalid_geo_target:
                raise
            LOG.warning(
                "Failed to parse proxy_location as GeoTarget",
                db_value=redact_proxy_location(value),
                error=_safe_error(e),
            )

    # Try as ProxyLocation enum
    try:
        result = ProxyLocation(value)
        return result
    except ValueError:
        # If all else fails, return as-is (shouldn't happen with valid data)
        LOG.warning("Failed to deserialize proxy_location", db_value=redact_proxy_location(value))
        return None


def serialize_proxy_location(proxy_location: ProxyLocationInput) -> str | None:
    """
    Serialize proxy_location for database storage.

    Converts GeoTarget objects or dicts to JSON strings, passes through
    ProxyLocation enum values as-is, and returns None for None.
    """
    result: str | None = None
    if proxy_location is None:
        result = None
    elif isinstance(proxy_location, GeoTarget):
        result = json.dumps(proxy_location.model_dump())
    elif isinstance(proxy_location, dict):
        result = json.dumps(proxy_location)
    elif isinstance(proxy_location, ProxyLocation):
        result = proxy_location.value
    else:
        raise TypeError(f"Unsupported proxy_location type: {type(proxy_location).__name__}")

    LOG.debug(
        "Serializing proxy_location for DB",
        input_type=type(proxy_location).__name__,
        input_value=redact_proxy_location(proxy_location),
        serialized_value=redact_proxy_location(result),
    )
    return result


def _scrub_nul_chars(obj: typing.Any) -> typing.Any:
    # PG text/jsonb cannot store NUL; strip it pre-serialization so strings that
    # spell out the escape sequence (\u0000) are not affected.
    if isinstance(obj, str):
        return obj.replace("\x00", "") if "\x00" in obj else obj
    if isinstance(obj, dict):
        return {_scrub_nul_chars(k): _scrub_nul_chars(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_scrub_nul_chars(item) for item in obj]
    if isinstance(obj, tuple):
        return tuple(_scrub_nul_chars(item) for item in obj)
    return obj


@typing.no_type_check
def _custom_json_serializer(*args, **kwargs) -> str:
    """
    Encodes json in the same way that pydantic does.
    """
    if args:
        args = (_scrub_nul_chars(args[0]),) + args[1:]
    return json.dumps(*args, default=pydantic_encoder, **kwargs)


def as_stored_json(value: typing.Any) -> typing.Any:
    """Return value as a JSON column hands it back after a write: NULs stripped, non-JSON types encoded."""
    if value is None:
        return None
    return _scrub_nul_chars(json.loads(_custom_json_serializer(value)))


class _GuardedJsonbValue(typing.NamedTuple):
    value: Any
    # None when the size was never taken: a scalar fast path, or a failed serialization.
    size_bytes: int | None
    serialized: str | None = None


def _guard_jsonb_size(value: Any, *, context: dict | None = None) -> _GuardedJsonbValue:
    # Fast-path: None and scalars can't approach the cap; skip the full re-serialization
    # that 99.9% of writes would pay for nothing.
    if value is None or isinstance(value, (bool, int, float)):
        return _GuardedJsonbValue(value, None)
    if isinstance(value, str) and len(value) <= OUTPUT_PARAMETER_MAX_VALUE_BYTES:
        return _GuardedJsonbValue(value, None)

    try:
        serialized = _custom_json_serializer(value)
    except Exception:
        LOG.warning(
            "Failed to measure jsonb value size; passing through unchanged",
            exc_info=True,
            context=context or {},
        )
        return _GuardedJsonbValue(value, None)

    size_bytes = len(serialized.encode("utf-8"))
    if size_bytes <= OUTPUT_PARAMETER_MAX_VALUE_BYTES:
        return _GuardedJsonbValue(value, size_bytes, serialized)

    LOG.warning(
        "Truncating oversized jsonb value",
        original_size_bytes=size_bytes,
        limit_bytes=OUTPUT_PARAMETER_MAX_VALUE_BYTES,
        **(context or {}),
    )
    return _GuardedJsonbValue(
        {
            "truncated": True,
            "reason": "exceeded_max_jsonb_value_size",
            "original_size_bytes": size_bytes,
            "limit_bytes": OUTPUT_PARAMETER_MAX_VALUE_BYTES,
        },
        size_bytes,
    )


def truncate_oversized_jsonb_value(value: typing.Any, *, context: dict | None = None) -> typing.Any:
    """Fail-open size guard for jsonb-column writes (SKY-9779)."""
    return _guard_jsonb_size(value, context=context).value


class CappedJsonbWrite(typing.NamedTuple):
    """The raw value and any response-sized cache to persist."""

    value: Any
    capped_value: Any | None
    extracted_information: list[Any] | None = None


def capped_jsonb_write(
    value: Any, *, context: dict | None = None, with_extracted_information: bool = False
) -> CappedJsonbWrite:
    """Apply the storage guard and precompute the capped copy run-detail reads need.

    Capping costs a pass over the value, so pay it here — once, on the worker — instead of on
    the API event loop on every view of the run. An ordinary write skips it on the size the
    storage guard already measured, without serializing again: ``_custom_json_serializer``
    escapes non-ASCII and pads its separators, so its byte count is never below the compact
    wire size the response cap measures.
    """
    guarded = _guard_jsonb_size(value, context=context)
    if guarded.value is not value:
        # The storage guard replaced the value with a marker, which is already tiny.
        return CappedJsonbWrite(guarded.value, None)
    if value is None or isinstance(value, (bool, int, float)):
        return CappedJsonbWrite(value, None)
    # Through the module, not a local binding: the cap has one runtime source of truth.
    if guarded.size_bytes is not None and guarded.size_bytes <= response_value_caps.RUN_RESPONSE_MAX_VALUE_BYTES:
        return CappedJsonbWrite(value, None)

    try:
        stored_value = json.loads(guarded.serialized) if guarded.serialized is not None else as_stored_json(value)
    except Exception:
        LOG.warning("Failed to normalize jsonb value for response capping; leaving it uncached", exc_info=True)
        return CappedJsonbWrite(value, None)

    capped = precomputed_capped_value(stored_value, **(context or {}))
    if capped is None:
        return CappedJsonbWrite(value, None)
    extracted_information = None
    if with_extracted_information:
        extracted_information = capped_extracted_information(
            collect_extracted_information(stored_value), **(context or {})
        )
    return CappedJsonbWrite(value, capped, extracted_information)


def prefer_capped_columns(table: Table, *, raw: str, capped: str) -> list[ColumnElement[Any]]:
    """``table``'s columns with ``raw`` replaced by ``COALESCE(capped, raw)`` under its own name.

    Postgres COALESCE stops at its first non-null argument, so a row that has a capped copy
    never dereferences the raw column's TOAST pointer: the multi-megabyte value is neither
    decompressed nor sent. Rows written before the capped column existed fall through to the
    raw value and the reader trims it on the fly.
    """
    return [
        func.coalesce(table.c[capped], table.c[raw], type_=table.c[raw].type).label(raw)
        if column.name == raw
        else column
        for column in table.c
        if column.name != capped
    ]


def convert_to_task(
    task_obj: TaskModel | Row[tuple[Any, ...]], debug_enabled: bool = False, workflow_permanent_id: str | None = None
) -> Task:
    if debug_enabled:
        LOG.debug("Converting TaskModel to Task", task_id=task_obj.task_id)
    extracted_information = (
        task_obj._mapping.get("extracted_information") if isinstance(task_obj, Row) else task_obj.extracted_information
    )
    if extracted_information is not None and not isinstance(extracted_information, (dict, list, str)):
        # LLM extraction can store a bare JSON scalar (bool/int/float); coerce to its JSON
        # string form so one such row can't fail Task validation and break a whole listing.
        extracted_information = json.dumps(extracted_information, default=str)
    task = Task(
        task_id=task_obj.task_id,
        status=TaskStatus(task_obj.status),
        created_at=task_obj.created_at,
        modified_at=task_obj.modified_at,
        task_type=task_obj.task_type,
        title=task_obj.title,
        url=task_obj.url,
        complete_criterion=task_obj.complete_criterion,
        terminate_criterion=task_obj.terminate_criterion,
        include_action_history_in_verification=task_obj.include_action_history_in_verification,
        include_extracted_text=task_obj.include_extracted_text,
        webhook_callback_url=task_obj.webhook_callback_url,
        webhook_failure_reason=task_obj.webhook_failure_reason,
        totp_verification_url=task_obj.totp_verification_url,
        totp_identifier=task_obj.totp_identifier,
        otp_request_id=task_obj.otp_request_id,
        navigation_goal=task_obj.navigation_goal,
        data_extraction_goal=task_obj.data_extraction_goal,
        navigation_payload=task_obj.navigation_payload,
        extracted_information=extracted_information,
        failure_reason=task_obj.failure_reason,
        organization_id=task_obj.organization_id,
        proxy_location=deserialize_proxy_location(task_obj.proxy_location),
        extracted_information_schema=task_obj.extracted_information_schema,
        extra_http_headers=task_obj.extra_http_headers,
        cdp_connect_headers=task_obj.cdp_connect_headers,
        workflow_run_id=task_obj.workflow_run_id,
        attempt_number=task_obj.attempt_number,
        workflow_permanent_id=workflow_permanent_id,
        order=task_obj.order,
        retry=task_obj.retry,
        max_steps_per_run=task_obj.max_steps_per_run,
        error_code_mapping=task_obj.error_code_mapping,
        workflow_system_prompt=task_obj.workflow_system_prompt,
        errors=task_obj.errors,
        application=task_obj.application,
        model=task_obj.model,
        queued_at=task_obj.queued_at,
        started_at=task_obj.started_at,
        finished_at=task_obj.finished_at,
        max_screenshot_scrolls=task_obj.max_screenshot_scrolling_times,
        browser_session_id=task_obj.browser_session_id,
        requested_by=task_obj.requested_by,
        browser_address=task_obj.browser_address,
        download_timeout=task_obj.download_timeout,
        # The final recording match's claim is row bookkeeping, read only by the task repository's guarded writers.
        failure_category=without_final_har_user_match(task_obj.failure_category),
    )
    if unstored := recall(task_obj.task_id, task_obj.task_id):
        task = task.model_copy(update=unstored)
    return task


def _unless_removed(address: str | None) -> str | None:
    """A clean-up writes SCRUBBED_VALUE over an address too, and the schemas refuse that as a URL."""
    return None if address == SCRUBBED_VALUE else address


def convert_to_task_v2(task_v2_model: TaskV2Model, debug_enabled: bool = False) -> TaskV2:
    if debug_enabled:
        LOG.debug("Converting TaskV2Model to TaskV2", observer_cruise_id=task_v2_model.observer_cruise_id)
    task_v2_data = {column.name: getattr(task_v2_model, column.name) for column in TaskV2Model.__table__.columns}
    task_v2_data["url"] = _unless_removed(task_v2_model.url)
    task_v2_data["webhook_callback_url"] = _unless_removed(task_v2_model.webhook_callback_url)
    #  Deserialize proxy_location FIRST (string → GeoTarget), otherwise model_validate will fail for city/state proxy selections
    task_v2_data["proxy_location"] = deserialize_proxy_location(task_v2_model.proxy_location)
    task_v2_data |= recall(task_v2_model.observer_cruise_id, task_v2_model.observer_cruise_id) or {}
    return TaskV2.model_validate(task_v2_data)


def convert_to_ember_chat_message(
    message_model: EmberChatMessageModel, debug_enabled: bool = False
) -> EmberChatMessageSchema:
    if debug_enabled:
        LOG.debug(
            "Converting EmberChatMessage to EmberChatMessageSchema",
            workflow_copilot_chat_message_id=message_model.ember_chat_message_id,
        )
    raw_outcome = message_model.turn_outcome
    parsed_outcome: TurnOutcome | None = None
    if isinstance(raw_outcome, dict):
        try:
            parsed_outcome = TurnOutcome.model_validate(raw_outcome)
        except Exception as exc:
            LOG.warning(
                "Failed to parse TurnOutcome from chat row, treating as None",
                workflow_copilot_chat_message_id=message_model.ember_chat_message_id,
                error=_safe_error(exc),
            )
            parsed_outcome = None
    raw_narrative = message_model.narrative_payload
    narrative_payload_unreadable = False
    if raw_narrative is not None:
        try:
            _NARRATIVE_PAYLOAD_ADAPTER.validate_python(raw_narrative)
        except Exception as exc:
            # One unreadable row must not fail the whole chat read: a payload shape change lands
            # while every chat still holds rows written under the previous shape.
            LOG.warning(
                "Failed to parse the narrative payload from a chat row, treating as None",
                workflow_copilot_chat_message_id=message_model.ember_chat_message_id,
                error=_safe_error(exc),
            )
            raw_narrative = None
            narrative_payload_unreadable = True
    raw_attachments = message_model.attached_files
    attached_files: list[EmberAttachedFile] = []
    if isinstance(raw_attachments, list):
        for entry in raw_attachments:
            try:
                attached_files.append(EmberAttachedFile.model_validate(entry))
            except Exception as exc:
                LOG.warning(
                    "Failed to parse an attached file from a chat row, dropping it",
                    workflow_copilot_chat_message_id=message_model.ember_chat_message_id,
                    error=_safe_error(exc),
                )
    message = EmberChatMessageSchema(
        workflow_copilot_chat_message_id=message_model.ember_chat_message_id,
        workflow_copilot_chat_id=message_model.ember_chat_id,
        sender=message_model.sender,
        content=message_model.content,
        audio_artifact_id=message_model.audio_artifact_id,
        attached_files=attached_files,
        global_llm_context=message_model.global_llm_context,
        turn_outcome=parsed_outcome,
        feedback=_message_feedback_from_row(message_model),
        created_at=message_model.created_at,
        modified_at=message_model.modified_at,
    )
    # Assign after construction because TypedDict validation drops additive fields from newer workers.
    message.narrative_payload = raw_narrative
    message._narrative_payload_unreadable = narrative_payload_unreadable
    return message


def _message_feedback_from_row(message_model: EmberChatMessageModel) -> EmberMessageFeedback | None:
    if message_model.feedback_rating not in ("up", "down") or message_model.feedback_at is None:
        return None
    return EmberMessageFeedback(
        rating=message_model.feedback_rating,
        reason=message_model.feedback_reason,
        rated_at=message_model.feedback_at,
    )


def convert_to_step(step_model: StepModel, debug_enabled: bool = False) -> Step:
    if debug_enabled:
        LOG.debug("Converting StepModel to Step", step_id=step_model.step_id)
    return Step(
        task_id=step_model.task_id,
        step_id=step_model.step_id,
        created_at=step_model.created_at,
        modified_at=step_model.modified_at,
        status=StepStatus(step_model.status),
        output=recall(step_model.task_id, step_model.step_id) or step_model.output,
        order=step_model.order,
        is_last=step_model.is_last,
        retry_index=step_model.retry_index,
        organization_id=step_model.organization_id,
        input_token_count=step_model.input_token_count,
        output_token_count=step_model.output_token_count,
        reasoning_token_count=step_model.reasoning_token_count,
        cached_token_count=step_model.cached_token_count,
        step_cost=step_model.step_cost,
        last_llm_model=step_model.last_llm_model,
        created_by=step_model.created_by,
    )


def convert_to_organization(org_model: OrganizationModel) -> Organization:
    # Side effect: every org read records created_at in the process-wide cache that gives log lines org_age.
    remember_organization_created_at(org_model.organization_id, org_model.created_at)
    return Organization(
        organization_id=org_model.organization_id,
        organization_name=org_model.organization_name,
        slug=org_model.slug,
        webhook_callback_url=org_model.webhook_callback_url,
        max_steps_per_run=org_model.max_steps_per_run,
        max_steps_per_workflow_run=org_model.max_steps_per_workflow_run,
        max_retries_per_step=org_model.max_retries_per_step,
        domain=org_model.domain,
        bw_organization_id=org_model.bw_organization_id,
        bw_collection_ids=org_model.bw_collection_ids,
        artifact_url_expiry_seconds=org_model.artifact_url_expiry_seconds,
        default_llm_key=org_model.default_llm_key,
        default_secondary_llm_key=org_model.default_secondary_llm_key,
        created_at=org_model.created_at,
        modified_at=org_model.modified_at,
    )


async def rows_with_secret(rows: Iterable[OrganizationAuthTokenModel], secret: str) -> list[OrganizationAuthTokenModel]:
    """The rows whose stored token, decrypted when encrypted, equals ``secret``; undecryptable rows never match."""
    matches = []
    for row in rows:
        stored = row.token
        if row.encrypted_token and row.encrypted_method:
            try:
                stored = await encryptor.decrypt(row.encrypted_token, EncryptMethod(row.encrypted_method))
            except (TokenDecryptionError, ValueError):
                LOG.debug("Skipping undecryptable organization auth token", token_id=row.id)
                continue
        if stored and hmac.compare_digest(stored.encode("utf-8"), secret.encode("utf-8")):
            matches.append(row)
    return matches


async def convert_to_organization_auth_token(
    org_auth_token: OrganizationAuthTokenModel, token_type: str
) -> OrganizationAuthToken | AzureOrganizationAuthToken | BitwardenOrganizationAuthToken | TwilioOrganizationAuthToken:
    token = org_auth_token.token
    if org_auth_token.encrypted_token and org_auth_token.encrypted_method:
        token = await encryptor.decrypt(org_auth_token.encrypted_token, EncryptMethod(org_auth_token.encrypted_method))

    if token_type == OrganizationAuthTokenType.azure_client_secret_credential:
        credential = AzureClientSecretCredential.model_validate_json(token)
        return AzureOrganizationAuthToken(
            id=org_auth_token.id,
            organization_id=org_auth_token.organization_id,
            token_type=OrganizationAuthTokenType(org_auth_token.token_type),
            credential=credential,
            valid=org_auth_token.valid,
            expires_at=org_auth_token.expires_at,
            last_used_at=org_auth_token.last_used_at,
            key_lookup_digest=org_auth_token.key_lookup_digest,
            created_at=org_auth_token.created_at,
            modified_at=org_auth_token.modified_at,
        )
    elif token_type == OrganizationAuthTokenType.bitwarden_credential:
        credential = BitwardenCredential.model_validate_json(token)
        return BitwardenOrganizationAuthToken(
            id=org_auth_token.id,
            organization_id=org_auth_token.organization_id,
            token_type=OrganizationAuthTokenType(org_auth_token.token_type),
            credential=credential,
            valid=org_auth_token.valid,
            expires_at=org_auth_token.expires_at,
            last_used_at=org_auth_token.last_used_at,
            key_lookup_digest=org_auth_token.key_lookup_digest,
            created_at=org_auth_token.created_at,
            modified_at=org_auth_token.modified_at,
        )
    elif token_type == OrganizationAuthTokenType.twilio_credential:
        credential = TwilioCredential.model_validate_json(token)
        return TwilioOrganizationAuthToken(
            id=org_auth_token.id,
            organization_id=org_auth_token.organization_id,
            token_type=OrganizationAuthTokenType(org_auth_token.token_type),
            credential=credential,
            valid=org_auth_token.valid,
            expires_at=org_auth_token.expires_at,
            last_used_at=org_auth_token.last_used_at,
            key_lookup_digest=org_auth_token.key_lookup_digest,
            created_at=org_auth_token.created_at,
            modified_at=org_auth_token.modified_at,
        )
    else:
        return OrganizationAuthToken(
            id=org_auth_token.id,
            organization_id=org_auth_token.organization_id,
            token_type=OrganizationAuthTokenType(org_auth_token.token_type),
            token=token,
            valid=org_auth_token.valid,
            expires_at=org_auth_token.expires_at,
            last_used_at=org_auth_token.last_used_at,
            key_lookup_digest=org_auth_token.key_lookup_digest,
            created_at=org_auth_token.created_at,
            modified_at=org_auth_token.modified_at,
        )


def convert_to_artifact(artifact_model: ArtifactModel, debug_enabled: bool = False) -> Artifact:
    if debug_enabled:
        LOG.debug(
            "Converting ArtifactModel to Artifact",
            artifact_id=artifact_model.artifact_id,
        )

    artifact_type = ArtifactType.__members__.get(artifact_model.artifact_type.upper())
    if artifact_type is None:
        LOG.warning(
            "Unknown artifact type on read; reporting as UNKNOWN",
            artifact_id=artifact_model.artifact_id,
            artifact_type=artifact_model.artifact_type,
        )
        artifact_type = ArtifactType.UNKNOWN

    return Artifact(
        artifact_id=artifact_model.artifact_id,
        artifact_type=artifact_type,
        uri=artifact_model.uri,
        bundle_key=artifact_model.bundle_key,
        checksum=artifact_model.checksum,
        configured_name_sha256=artifact_model.configured_name_sha256,
        download_filename=artifact_model.download_filename,
        file_size=artifact_model.file_size,
        task_id=artifact_model.task_id,
        step_id=artifact_model.step_id,
        workflow_run_id=artifact_model.workflow_run_id,
        workflow_run_block_id=artifact_model.workflow_run_block_id,
        run_id=artifact_model.run_id,
        browser_session_id=artifact_model.browser_session_id,
        observer_cruise_id=artifact_model.observer_cruise_id,
        observer_thought_id=artifact_model.observer_thought_id,
        created_at=artifact_model.created_at,
        modified_at=artifact_model.modified_at,
        organization_id=artifact_model.organization_id,
    )


# Every field in which a block of April 2024 could hold parameters.
_OLD_PARAMETER_FIELDS = (
    "parameters",
    "loop_over",
    "smtp_host",
    "smtp_port",
    "smtp_username",
    "smtp_password",
    "output_parameter",
)


def _complete_old_definition(stored: dict[str, Any], workflow_id: str, created_at: datetime) -> dict[str, Any]:
    """A copy that has what older versions did not store: until May 2024 a block could have no output parameter, and
    until April 2024 a loop held a single `loop_block` and the definition had no `parameters`."""
    definition = copy.deepcopy(stored)
    blocks: list[dict[str, Any]] = []
    unvisited = list(definition["blocks"])
    while unvisited:
        block = unvisited.pop(0)
        if "loop_block" in block and "loop_blocks" not in block:
            block["loop_blocks"] = [block.pop("loop_block")]
        blocks.append(block)
        unvisited.extend(block.get("loop_blocks") or [])

    if "parameters" not in definition:
        held = [block.get(field) for block in blocks for field in _OLD_PARAMETER_FIELDS]
        used = [item for value in held if value for item in (value if isinstance(value, list) else [value])]
        used += [item["source"] for item in used if item.get("source")]
        definition["parameters"] = list({item["key"]: item for item in used}.values())

    parameters: list[dict[str, Any]] = definition["parameters"]
    owned = {block["output_parameter"]["key"] for block in blocks if block.get("output_parameter")}
    taken = owned | {parameter["key"] for parameter in parameters}
    unowned = {
        parameter["key"]: parameter
        for parameter in parameters
        if parameter["parameter_type"] == ParameterType.OUTPUT and parameter["key"] not in owned
    }
    for block in blocks:
        if block.get("output_parameter") is not None:
            continue
        key = default_key = f"{block['label']}_output"
        output = unowned.pop(key, None)
        if output is None:
            number = 1
            while key in taken:
                number += 1
                key = f"{default_key}_{number}"
            taken.add(key)
            # The same id on every load, so that a value a run stored under it is found again.
            digest = hashlib.sha256(f"{workflow_id}:{key}".encode()).digest()
            output = OutputParameter(
                output_parameter_id=f"{OUTPUT_PARAMETER_PREFIX}_{int.from_bytes(digest[:8]) >> 1}",
                key=key,
                description=f"Output parameter for block {block['label']}",
                workflow_id=workflow_id,
                created_at=created_at,
                modified_at=created_at,
            ).model_dump()
            parameters.append(output)
        block["output_parameter"] = output
    return definition


def load_workflow_definition(stored: dict[str, Any], *, workflow_id: str, created_at: datetime) -> WorkflowDefinition:
    """Read the definition of a workflow row. A row of an older shape is completed in memory only: what is saved today
    stays strict, and the row stays as it is."""
    try:
        return WorkflowDefinition.model_validate(stored)
    except pydantic.ValidationError:
        try:
            completed = _complete_old_definition(stored, workflow_id, created_at)
        except (AttributeError, KeyError, TypeError):
            # No version stored such a shape, so the call below raises the first error again.
            completed = stored
    return WorkflowDefinition.model_validate(completed)


def convert_to_workflow(
    workflow_model: WorkflowModel,
    debug_enabled: bool = False,
    is_template: bool = False,
) -> Workflow:
    """
    Convert a WorkflowModel to a Workflow pydantic model.

    Args:
        workflow_model: The database model to convert.
        debug_enabled: Whether to log debug messages.
        is_template: Whether this workflow is marked as a template.
            This is computed separately from the workflow_templates table
            since template status is at the workflow_permanent_id level,
            not the versioned workflow level.
    """
    if debug_enabled:
        LOG.debug(
            "Converting WorkflowModel to Workflow",
            workflow_id=workflow_model.workflow_id,
        )

    return Workflow(
        workflow_id=workflow_model.workflow_id,
        organization_id=workflow_model.organization_id,
        title=workflow_model.title,
        workflow_permanent_id=workflow_model.workflow_permanent_id,
        webhook_callback_url=workflow_model.webhook_callback_url,
        totp_verification_url=workflow_model.totp_verification_url,
        totp_identifier=workflow_model.totp_identifier,
        persist_browser_session=workflow_model.persist_browser_session,
        reuse_browser_session=workflow_model.reuse_browser_session,
        mask_secrets=workflow_model.mask_secrets,
        pin_saved_session_ip=workflow_model.pin_saved_session_ip,
        browser_profile_id=workflow_model.browser_profile_id,
        browser_profile_key=workflow_model.browser_profile_key,
        model=workflow_model.model,
        proxy_location=deserialize_proxy_location(workflow_model.proxy_location),
        max_screenshot_scrolls=workflow_model.max_screenshot_scrolling_times,
        max_elapsed_time_minutes=workflow_model.max_elapsed_time_minutes,
        version=workflow_model.version,
        is_saved_task=workflow_model.is_saved_task,
        is_template=is_template,
        description=workflow_model.description,
        workflow_definition=load_workflow_definition(
            workflow_model.workflow_definition,
            workflow_id=workflow_model.workflow_id,
            created_at=workflow_model.created_at,
        ),
        created_at=workflow_model.created_at,
        modified_at=workflow_model.modified_at,
        deleted_at=workflow_model.deleted_at,
        status=WorkflowStatus(workflow_model.status),
        extra_http_headers=workflow_model.extra_http_headers,
        cdp_connect_headers=workflow_model.cdp_connect_headers,
        run_with=workflow_model.run_with,
        browser_type=read_browser_type(workflow_model),
        ai_fallback=workflow_model.ai_fallback,
        cache_key=workflow_model.cache_key,
        adaptive_caching=workflow_model.adaptive_caching,
        enable_self_healing=workflow_model.enable_self_healing,
        code_version=workflow_model.code_version,
        generate_script_on_terminal=workflow_model.generate_script_on_terminal,
        run_sequentially=workflow_model.run_sequentially,
        sequential_key=workflow_model.sequential_key,
        folder_id=workflow_model.folder_id,
        import_error=workflow_model.import_error,
        created_by=workflow_model.created_by,
        edited_by=workflow_model.edited_by,
        edited_for=workflow_model.edited_for,
        requested_by=workflow_model.requested_by,
        build_source=workflow_model.build_source,
    )


def convert_to_workflow_run(
    workflow_run_model: WorkflowRunModel, workflow_title: str | None = None, debug_enabled: bool = False
) -> WorkflowRun:
    if debug_enabled:
        LOG.debug(
            "Converting WorkflowRunModel to WorkflowRun",
            workflow_run_id=workflow_run_model.workflow_run_id,
        )

    return WorkflowRun(
        workflow_run_id=workflow_run_model.workflow_run_id,
        workflow_permanent_id=workflow_run_model.workflow_permanent_id,
        parent_workflow_run_id=workflow_run_model.parent_workflow_run_id,
        workflow_id=workflow_run_model.workflow_id,
        organization_id=workflow_run_model.organization_id,
        browser_session_id=workflow_run_model.browser_session_id,
        debug_session_id=workflow_run_model.debug_session_id,
        browser_profile_id=workflow_run_model.browser_profile_id,
        browser_seed_source=workflow_run_model.browser_seed_source,
        browser_sink_profile_id=workflow_run_model.browser_sink_profile_id,
        start_fresh_browser=workflow_run_model.start_fresh_browser,
        reuse_browser_session=workflow_run_model.reuse_browser_session,
        reuse_bound_key=workflow_run_model.reuse_bound_key,
        workflow_definition_sha256=workflow_run_model.workflow_definition_sha256,
        task_queue=workflow_run_model.task_queue,
        status=WorkflowRunStatus[workflow_run_model.status],
        failure_reason=workflow_run_model.failure_reason,
        retried_from_workflow_run_id=workflow_run_model.retried_from_workflow_run_id,
        fallback_attempt=workflow_run_model.fallback_attempt,
        proxy_location=deserialize_proxy_location(workflow_run_model.proxy_location),
        webhook_callback_url=_unless_removed(workflow_run_model.webhook_callback_url),
        webhook_failure_reason=workflow_run_model.webhook_failure_reason,
        totp_verification_url=workflow_run_model.totp_verification_url,
        totp_identifier=workflow_run_model.totp_identifier,
        otp_request_id=workflow_run_model.otp_request_id,
        waiting_for_verification_code=workflow_run_model.waiting_for_verification_code or False,
        verification_code_identifier=workflow_run_model.verification_code_identifier,
        verification_code_polling_started_at=workflow_run_model.verification_code_polling_started_at,
        queued_at=workflow_run_model.queued_at,
        started_at=workflow_run_model.started_at,
        finished_at=workflow_run_model.finished_at,
        created_at=workflow_run_model.created_at,
        modified_at=workflow_run_model.modified_at,
        workflow_title=workflow_title,
        max_screenshot_scrolls=workflow_run_model.max_screenshot_scrolling_times,
        max_elapsed_time_minutes=workflow_run_model.max_elapsed_time_minutes,
        extra_http_headers=workflow_run_model.extra_http_headers,
        cdp_connect_headers=workflow_run_model.cdp_connect_headers,
        browser_address=workflow_run_model.browser_address,
        job_id=workflow_run_model.job_id,
        setup_completed=workflow_run_model.setup_completed,
        depends_on_workflow_run_id=workflow_run_model.depends_on_workflow_run_id,
        sequential_key=workflow_run_model.sequential_key,
        sequential_credential_id=workflow_run_model.sequential_credential_id,
        script_run=ScriptRunResponse.model_validate(workflow_run_model.script_run)
        if workflow_run_model.script_run
        else None,
        run_with=workflow_run_model.run_with,
        browser_type=read_browser_type(workflow_run_model),
        code_gen=workflow_run_model.code_gen,
        ai_fallback=workflow_run_model.ai_fallback,
        trigger_type=_safe_trigger_type(workflow_run_model.trigger_type),
        workflow_schedule_id=workflow_run_model.workflow_schedule_id,
        failure_category=workflow_run_model.failure_category,
        browser_settings=workflow_run_model.browser_settings,
        browser_settings_receipt=workflow_run_model.browser_settings_receipt,
        ignore_inherited_workflow_system_prompt=workflow_run_model.ignore_inherited_workflow_system_prompt,
        copilot_session_id=workflow_run_model.ember_session_id,
        requested_by=workflow_run_model.requested_by,
        created_by=workflow_run_model.created_by,
        credits_used=workflow_run_model.credits_used or 0,
        cached_credits_used=workflow_run_model.cached_credits_used or 0,
    )


def convert_to_workflow_parameter(
    workflow_parameter_model: WorkflowParameterModel, debug_enabled: bool = False
) -> WorkflowParameter:
    if debug_enabled:
        LOG.debug(
            "Converting WorkflowParameterModel to WorkflowParameter",
            workflow_parameter_id=workflow_parameter_model.workflow_parameter_id,
        )

    workflow_parameter_type = WorkflowParameterType[workflow_parameter_model.workflow_parameter_type.upper()]

    return WorkflowParameter(
        workflow_parameter_id=workflow_parameter_model.workflow_parameter_id,
        workflow_parameter_type=workflow_parameter_type,
        workflow_id=workflow_parameter_model.workflow_id,
        default_value=workflow_parameter_type.convert_value(workflow_parameter_model.default_value),
        sensitivity=WorkflowParameterSensitivity(workflow_parameter_model.sensitivity),
        key=workflow_parameter_model.key,
        description=workflow_parameter_model.description,
        created_at=workflow_parameter_model.created_at,
        modified_at=workflow_parameter_model.modified_at,
        deleted_at=workflow_parameter_model.deleted_at,
    )


def convert_to_aws_secret_parameter(
    aws_secret_parameter_model: AWSSecretParameterModel, debug_enabled: bool = False
) -> AWSSecretParameter:
    if debug_enabled:
        LOG.debug(
            "Converting AWSSecretParameterModel to AWSSecretParameter",
            aws_secret_parameter_id=aws_secret_parameter_model.aws_secret_parameter_id,
        )

    return AWSSecretParameter(
        aws_secret_parameter_id=aws_secret_parameter_model.aws_secret_parameter_id,
        workflow_id=aws_secret_parameter_model.workflow_id,
        key=aws_secret_parameter_model.key,
        description=aws_secret_parameter_model.description,
        aws_key=aws_secret_parameter_model.aws_key,
        created_at=aws_secret_parameter_model.created_at,
        modified_at=aws_secret_parameter_model.modified_at,
        deleted_at=aws_secret_parameter_model.deleted_at,
    )


def convert_to_bitwarden_login_credential_parameter(
    bitwarden_login_credential_parameter_model: BitwardenLoginCredentialParameterModel,
    debug_enabled: bool = False,
) -> BitwardenLoginCredentialParameter:
    if debug_enabled:
        LOG.debug(
            "Converting BitwardenLoginCredentialParameterModel to BitwardenLoginCredentialParameter",
            bitwarden_login_credential_parameter_id=bitwarden_login_credential_parameter_model.bitwarden_login_credential_parameter_id,
            bitwarden_collection_id=bitwarden_login_credential_parameter_model.bitwarden_collection_id,
        )

    return BitwardenLoginCredentialParameter(
        bitwarden_login_credential_parameter_id=bitwarden_login_credential_parameter_model.bitwarden_login_credential_parameter_id,
        workflow_id=bitwarden_login_credential_parameter_model.workflow_id,
        key=bitwarden_login_credential_parameter_model.key,
        description=bitwarden_login_credential_parameter_model.description,
        bitwarden_client_id_aws_secret_key=bitwarden_login_credential_parameter_model.bitwarden_client_id_aws_secret_key,
        bitwarden_client_secret_aws_secret_key=bitwarden_login_credential_parameter_model.bitwarden_client_secret_aws_secret_key,
        bitwarden_master_password_aws_secret_key=bitwarden_login_credential_parameter_model.bitwarden_master_password_aws_secret_key,
        bitwarden_collection_id=bitwarden_login_credential_parameter_model.bitwarden_collection_id,
        bitwarden_item_id=bitwarden_login_credential_parameter_model.bitwarden_item_id,
        url_parameter_key=bitwarden_login_credential_parameter_model.url_parameter_key,
        totp_identifier=bitwarden_login_credential_parameter_model.totp_identifier,
        created_at=bitwarden_login_credential_parameter_model.created_at,
        modified_at=bitwarden_login_credential_parameter_model.modified_at,
        deleted_at=bitwarden_login_credential_parameter_model.deleted_at,
    )


def convert_to_bitwarden_sensitive_information_parameter(
    bitwarden_sensitive_information_parameter_model: BitwardenSensitiveInformationParameterModel,
    debug_enabled: bool = False,
) -> BitwardenSensitiveInformationParameter:
    if debug_enabled:
        LOG.debug(
            "Converting BitwardenSensitiveInformationParameterModel to BitwardenSensitiveInformationParameter",
            bitwarden_sensitive_information_parameter_id=bitwarden_sensitive_information_parameter_model.bitwarden_sensitive_information_parameter_id,
        )

    return BitwardenSensitiveInformationParameter(
        bitwarden_sensitive_information_parameter_id=bitwarden_sensitive_information_parameter_model.bitwarden_sensitive_information_parameter_id,
        workflow_id=bitwarden_sensitive_information_parameter_model.workflow_id,
        key=bitwarden_sensitive_information_parameter_model.key,
        description=bitwarden_sensitive_information_parameter_model.description,
        bitwarden_client_id_aws_secret_key=bitwarden_sensitive_information_parameter_model.bitwarden_client_id_aws_secret_key,
        bitwarden_client_secret_aws_secret_key=bitwarden_sensitive_information_parameter_model.bitwarden_client_secret_aws_secret_key,
        bitwarden_master_password_aws_secret_key=bitwarden_sensitive_information_parameter_model.bitwarden_master_password_aws_secret_key,
        bitwarden_collection_id=bitwarden_sensitive_information_parameter_model.bitwarden_collection_id,
        bitwarden_identity_key=bitwarden_sensitive_information_parameter_model.bitwarden_identity_key,
        bitwarden_identity_fields=bitwarden_sensitive_information_parameter_model.bitwarden_identity_fields,
        created_at=bitwarden_sensitive_information_parameter_model.created_at,
        modified_at=bitwarden_sensitive_information_parameter_model.modified_at,
        deleted_at=bitwarden_sensitive_information_parameter_model.deleted_at,
    )


def convert_to_output_parameter(
    output_parameter_model: OutputParameterModel, debug_enabled: bool = False
) -> OutputParameter:
    if debug_enabled:
        LOG.debug(
            "Converting OutputParameterModel to OutputParameter",
            output_parameter_id=output_parameter_model.output_parameter_id,
        )

    return OutputParameter(
        output_parameter_id=output_parameter_model.output_parameter_id,
        key=output_parameter_model.key,
        description=output_parameter_model.description,
        workflow_id=output_parameter_model.workflow_id,
        created_at=output_parameter_model.created_at,
        modified_at=output_parameter_model.modified_at,
        deleted_at=output_parameter_model.deleted_at,
    )


def convert_to_workflow_run_output_parameter(
    workflow_run_output_parameter_model: WorkflowRunOutputParameterModel,
    debug_enabled: bool = False,
) -> WorkflowRunOutputParameter:
    if debug_enabled:
        LOG.debug(
            "Converting WorkflowRunOutputParameterModel to WorkflowRunOutputParameter",
            workflow_run_id=workflow_run_output_parameter_model.workflow_run_id,
            output_parameter_id=workflow_run_output_parameter_model.output_parameter_id,
        )

    return WorkflowRunOutputParameter(
        workflow_run_id=workflow_run_output_parameter_model.workflow_run_id,
        output_parameter_id=workflow_run_output_parameter_model.output_parameter_id,
        value=workflow_run_output_parameter_model.value,
        created_at=workflow_run_output_parameter_model.created_at,
        precomputed_extracted_information=(
            None
            if "capped_extracted_information" in inspect(workflow_run_output_parameter_model).unloaded
            else workflow_run_output_parameter_model.capped_extracted_information
        ),
    )


def convert_to_workflow_run_parameter(
    workflow_run_parameter_model: WorkflowRunParameterModel,
    workflow_parameter: WorkflowParameter,
    debug_enabled: bool = False,
) -> WorkflowRunParameter:
    if debug_enabled:
        LOG.debug(
            "Converting WorkflowRunParameterModel to WorkflowRunParameter",
            workflow_run_id=workflow_run_parameter_model.workflow_run_id,
            workflow_parameter_id=workflow_run_parameter_model.workflow_parameter_id,
        )

    value = workflow_run_parameter_model.value
    # Retention scrubbing overwrites the value with SCRUBBED_VALUE whatever the declared type, so it is not convertible.
    if value != SCRUBBED_VALUE:
        value = workflow_parameter.workflow_parameter_type.convert_value(value)
    return WorkflowRunParameter(
        workflow_run_id=workflow_run_parameter_model.workflow_run_id,
        workflow_parameter_id=workflow_run_parameter_model.workflow_parameter_id,
        value=value,
        created_at=workflow_run_parameter_model.created_at,
    )


def downloaded_file_count_from_output(output: dict | list | str | None) -> int | None:
    if isinstance(output, dict):
        downloaded_files = output.get("downloaded_files")
        if isinstance(downloaded_files, list):
            return len(downloaded_files)
    return None


def _agent_step_tool_calls(workflow_run_block_model: WorkflowRunBlockModel) -> list[AgentStepToolCall] | None:
    state = inspect(workflow_run_block_model, raiseerr=False)
    if state is not None and "tool_calls" in state.unloaded:
        return None
    stored = workflow_run_block_model.tool_calls
    # The jsonb size guard stores a marker dict in place of an oversized list.
    if not isinstance(stored, list):
        return None
    calls: list[AgentStepToolCall] = []
    for entry in stored:
        try:
            calls.append(AgentStepToolCall.model_validate(entry))
        except pydantic.ValidationError as e:
            LOG.warning(
                "Dropped an invalid agent step tool call",
                workflow_run_block_id=workflow_run_block_model.workflow_run_block_id,
                errors=[(error["loc"], error["type"]) for error in e.errors(include_url=False, include_input=False)],
            )
    return calls


def convert_to_workflow_run_block(
    workflow_run_block_model: WorkflowRunBlockModel,
    task: Task | None = None,
) -> WorkflowRunBlock:
    block = WorkflowRunBlock(
        workflow_run_block_id=workflow_run_block_model.workflow_run_block_id,
        workflow_run_id=workflow_run_block_model.workflow_run_id,
        attempt_number=workflow_run_block_model.attempt_number,
        block_workflow_run_id=workflow_run_block_model.block_workflow_run_id,
        organization_id=workflow_run_block_model.organization_id,
        parent_workflow_run_block_id=workflow_run_block_model.parent_workflow_run_block_id,
        description=workflow_run_block_model.description,
        block_type=BlockType(workflow_run_block_model.block_type),
        label=workflow_run_block_model.label,
        status=BlockStatus(workflow_run_block_model.status),
        output=workflow_run_block_model.output,
        continue_on_failure=workflow_run_block_model.continue_on_failure,
        failure_reason=workflow_run_block_model.failure_reason,
        final_url=workflow_run_block_model.final_url,
        finish_reason=recall(workflow_run_block_model.task_id, workflow_run_block_model.workflow_run_block_id)
        or workflow_run_block_model.finish_reason,
        error_codes=workflow_run_block_model.error_codes or [],
        engine=workflow_run_block_model.engine,
        task_id=workflow_run_block_model.task_id,
        loop_values=workflow_run_block_model.loop_values,
        current_value=workflow_run_block_model.current_value,
        current_index=workflow_run_block_model.current_index,
        recipients=workflow_run_block_model.recipients,
        attachments=workflow_run_block_model.attachments,
        subject=workflow_run_block_model.subject,
        body=workflow_run_block_model.body,
        prompt=workflow_run_block_model.prompt,
        created_at=workflow_run_block_model.created_at,
        modified_at=workflow_run_block_model.modified_at,
        instructions=workflow_run_block_model.instructions,
        positive_descriptor=workflow_run_block_model.positive_descriptor,
        negative_descriptor=workflow_run_block_model.negative_descriptor,
        executed_branch_id=workflow_run_block_model.executed_branch_id,
        executed_branch_expression=workflow_run_block_model.executed_branch_expression,
        executed_branch_result=workflow_run_block_model.executed_branch_result,
        executed_branch_next_block=workflow_run_block_model.executed_branch_next_block,
        script_run=ScriptRunResponse.model_validate(workflow_run_block_model.script_run)
        if workflow_run_block_model.script_run
        else None,
        downloaded_file_count=workflow_run_block_model.downloaded_file_count,
        tool_calls=_agent_step_tool_calls(workflow_run_block_model),
    )
    if task:
        if task.finished_at and task.started_at:
            duration = task.finished_at - task.started_at
            block.duration = duration.total_seconds()
        block.url = task.url
        block.navigation_goal = task.navigation_goal
        block.navigation_payload = task.navigation_payload
        block.data_extraction_goal = task.data_extraction_goal
        block.data_schema = task.extracted_information_schema
        block.terminate_criterion = task.terminate_criterion
        block.complete_criterion = task.complete_criterion
        block.include_action_history_in_verification = task.include_action_history_in_verification
        block.include_extracted_text = task.include_extracted_text

    return block


def convert_to_script(script_model: ScriptModel) -> Script:
    return Script(
        script_revision_id=script_model.script_revision_id,
        script_id=script_model.script_id,
        organization_id=script_model.organization_id,
        run_id=script_model.run_id,
        version=script_model.version,
        created_at=script_model.created_at,
        modified_at=script_model.modified_at,
        deleted_at=script_model.deleted_at,
    )


def convert_to_script_file(script_file_model: ScriptFileModel) -> ScriptFile:
    return ScriptFile(
        file_id=script_file_model.file_id,
        script_revision_id=script_file_model.script_revision_id,
        script_id=script_file_model.script_id,
        organization_id=script_file_model.organization_id,
        file_path=script_file_model.file_path,
        file_name=script_file_model.file_name,
        file_type=script_file_model.file_type,
        content_hash=script_file_model.content_hash,
        file_size=script_file_model.file_size,
        mime_type=script_file_model.mime_type,
        encoding=script_file_model.encoding,
        artifact_id=script_file_model.artifact_id,
        created_at=script_file_model.created_at,
        modified_at=script_file_model.modified_at,
    )


def convert_to_script_block(script_block_model: ScriptBlockModel) -> ScriptBlock:
    return ScriptBlock(
        script_block_id=script_block_model.script_block_id,
        organization_id=script_block_model.organization_id,
        script_id=script_block_model.script_id,
        script_revision_id=script_block_model.script_revision_id,
        script_block_label=script_block_model.script_block_label,
        script_file_id=script_block_model.script_file_id,
        run_signature=script_block_model.run_signature,
        workflow_run_id=script_block_model.workflow_run_id,
        workflow_run_block_id=script_block_model.workflow_run_block_id,
        input_fields=script_block_model.input_fields,
        requires_agent=script_block_model.requires_agent,
        created_at=script_block_model.created_at,
        modified_at=script_block_model.modified_at,
        deleted_at=script_block_model.deleted_at,
    )


def hydrate_action(action_model: ActionModel, empty_element_id: bool = False) -> Action:
    """
    Convert ActionModel to the appropriate Action type based on action_type.
    The action_json contains all the metadata of different types of actions.
    """
    # Create base action data from the model
    element_id = action_model.element_id
    if empty_element_id:
        element_id = element_id or ""
    action_data = {
        "action_type": action_model.action_type,
        "status": action_model.status,
        "action_id": action_model.action_id,
        "source_action_id": action_model.source_action_id,
        "organization_id": action_model.organization_id,
        "workflow_run_id": action_model.workflow_run_id,
        "task_id": action_model.task_id,
        "step_id": action_model.step_id,
        "step_order": action_model.step_order,
        "action_order": action_model.action_order,
        "confidence_float": action_model.confidence_float,
        "reasoning": action_model.reasoning,
        "intention": action_model.intention,
        "response": action_model.response,
        "element_id": element_id,
        "skyvern_element_hash": action_model.skyvern_element_hash,
        "skyvern_element_data": action_model.skyvern_element_data,
        "screenshot_artifact_id": action_model.screenshot_artifact_id,
        "started_at": action_model.started_at,
        "finished_at": action_model.finished_at,
        "created_at": action_model.created_at,
        "modified_at": action_model.modified_at,
    }

    model_timestamp_fields = _MODEL_TIMESTAMP_FIELDS
    if action_json := recall(action_model.task_id, action_model.action_id) or action_model.action_json:
        for key, value in action_json.items():
            if value is not None and key not in model_timestamp_fields:
                action_data[key] = value

    # Get the appropriate action class and instantiate it. Fall back to base Action on
    # validation/lookup failure so a single malformed row never poisons list endpoints
    # like the workflow run timeline (SKY-9512).
    action_class = ACTION_TYPE_TO_CLASS.get(action_model.action_type)
    if action_class is None:
        LOG.warning(
            "Unknown action_type in DB, hydrating as base Action",
            action_id=action_model.action_id,
            action_type=action_model.action_type,
        )
        return _hydrate_as_base_action(action_data, action_model)

    try:
        return action_class(**action_data)
    except pydantic.ValidationError as exc:
        LOG.warning(
            "Failed to hydrate action as typed subclass, falling back to base Action",
            action_id=action_model.action_id,
            action_type=action_model.action_type,
            errors=exc.errors(),
        )
        return _hydrate_as_base_action(action_data, action_model)


def _hydrate_as_base_action(action_data: dict[str, typing.Any], action_model: ActionModel) -> Action:
    """Construct a base Action, dropping fields the base model rejects.

    The action_json may contain subclass-only fields (e.g. MoveAction.x) or values that
    fail validation against the base Action schema. Strip anything the base model can't
    accept so we always return *something* renderable for the UI.
    """
    try:
        return Action(**action_data)
    except pydantic.ValidationError:
        minimal: dict[str, typing.Any] = {
            "action_type": action_model.action_type,
            "status": action_model.status,
            "action_id": action_model.action_id,
            "organization_id": action_model.organization_id,
            "workflow_run_id": action_model.workflow_run_id,
            "task_id": action_model.task_id,
            "step_id": action_model.step_id,
            "started_at": action_model.started_at,
            "finished_at": action_model.finished_at,
            "created_at": action_model.created_at,
            "modified_at": action_model.modified_at,
        }
        try:
            return Action(**minimal)
        except pydantic.ValidationError:
            return Action.model_construct(**minimal)


def convert_to_workflow_schedule(
    workflow_schedule_model: WorkflowScheduleModel, debug_enabled: bool = False
) -> WorkflowSchedule:
    if debug_enabled:
        LOG.debug(
            "Converting WorkflowScheduleModel to WorkflowSchedule",
            workflow_schedule_id=workflow_schedule_model.workflow_schedule_id,
        )
    return WorkflowSchedule.model_validate(workflow_schedule_model)

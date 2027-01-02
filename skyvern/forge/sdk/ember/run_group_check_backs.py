from __future__ import annotations

import asyncio
import time
from typing import Any
from uuid import uuid4

import structlog
from fastapi import HTTPException, status

from skyvern.forge import app
from skyvern.forge.sdk.api.llm.us_only import hold_context_to_us_only
from skyvern.forge.sdk.core.event_source_stream import EventSourceStream
from skyvern.forge.sdk.db.datetime_utils import naive_utc_now
from skyvern.forge.sdk.db.repositories.workflow_run_groups import MAX_PROGRESS_DELIVERY_FAILURES
from skyvern.forge.sdk.ember.interruption import INTERRUPTED_TERMINAL_REASON
from skyvern.forge.sdk.ember.tools.account_groups import CHECK_BACK_CONSUMER_PREFIX
from skyvern.forge.sdk.ember.turn_outcome import UNEXPECTED_ERROR_TERMINAL_REASON
from skyvern.forge.sdk.routes.ember import (
    CHECK_BACK_TURN_MESSAGE,
    EMBER_RECOVERABLE_FAILURE_TERMINAL_REASON,
    EMBER_TURN_RUNNING_REFUSED,
    _reconcile_interrupted_ember_turns,
    run_ember_turn,
)
from skyvern.forge.sdk.schemas.ember import EmberChatMessage, EmberChatRequest, EmberChatSender, EmberStreamErrorUpdate
from skyvern.forge.sdk.schemas.ember_turn_outcome import ResponseKind, TurnOutcome
from skyvern.forge.sdk.services.request_principal import (
    AuthKind,
    RequestPrincipal,
    bind_rebuilt_principal,
    enforce_principal_role,
)
from skyvern.schemas.workflow_run_groups import ProgressDelivery
from skyvern.services import workflow_run_group_service
from skyvern.services.workflow_run_group_service import ProgressConsumerBusy

LOG = structlog.get_logger()

CHECK_BACK_REFUSED_TERMINAL_REASON = "check_back_not_authorized"
CHECK_BACK_REFUSED_MESSAGE = (
    "The check-back on run group {workflow_run_group_id} came due, but no turn was opened: the person who set it "
    "could not be confirmed as able to edit this workflow and read its runs. It opens once they can."
)
CHECK_BACK_KEY_INVALID_MESSAGE = (
    "The check-back on run group {workflow_run_group_id} came due, but no turn was opened: the organization key that "
    "set it is no longer valid."
)
CHECK_BACK_DROPPED_MESSAGE = (
    "The check-back on run group {workflow_run_group_id} stopped after {failures} failed tries to open a turn. Ask "
    "Ember to set it again."
)
CHECK_BACK_DROPPED_TERMINAL_REASON = "check_back_dropped"
_FAILED_TERMINAL_REASONS = frozenset({EMBER_RECOVERABLE_FAILURE_TERMINAL_REASON, UNEXPECTED_ERROR_TERMINAL_REASON})
# A turn a person stopped, or took over with a message, ends as cancelled and counts as delivered; a cancel nobody
# asked for, such as a deploy, is recorded as interrupted and delivered again.
_UNDELIVERED_TERMINAL_REASONS = _FAILED_TERMINAL_REASONS | {INTERRUPTED_TERMINAL_REASON}


class CheckBackTurnFailed(Exception):
    pass


class DroppedEventStream(EventSourceStream):
    """A turn with no client: every event is dropped, as for a client that went away."""

    def __init__(self) -> None:
        self.refused = False

    async def send(self, data: Any) -> bool:
        if isinstance(data, EmberStreamErrorUpdate) and data.error == EMBER_TURN_RUNNING_REFUSED:
            self.refused = True
        return True

    async def is_disconnected(self) -> bool:
        return True

    async def close(self) -> None:
        return None


async def _authorized(principal: RequestPrincipal, workflow_copilot_chat_id: str) -> bool:
    try:
        await enforce_principal_role(principal, "workflow.update")
        await enforce_principal_role(principal, "workflow_run.read")
        await app.AGENT_FUNCTION.enforce_folder_access(
            principal, "workflow.update", {"workflow_copilot_chat_id": workflow_copilot_chat_id}
        )
    except HTTPException as e:
        if e.status_code == status.HTTP_503_SERVICE_UNAVAILABLE:
            raise ProgressConsumerBusy from e
        if e.status_code not in (401, 402, 403):
            raise
        return False
    return True


def _outcome_reasons(messages: list[EmberChatMessage], sender: EmberChatSender, arm_id: str) -> set[str | None]:
    return {
        message.turn_outcome.terminal_reason
        for message in messages
        if message.sender == sender
        and message.turn_outcome is not None
        and message.turn_outcome.check_back_arm_id == arm_id
    }


async def _resolve_api_key(principal: RequestPrincipal, organization_id: str, arming_key: str | None) -> str | None:
    request_key = arming_key or await app.AGENT_FUNCTION.resolve_org_api_key(organization_id)
    if request_key is None:
        # OSS keeps the organization's key only in the database; the loopback hook below still narrows it.
        token = await app.DATABASE.organizations.get_valid_org_auth_token(organization_id, "api")
        request_key = token.token if token is not None else None
    return await app.AGENT_FUNCTION.resolve_ember_loopback_api_key(principal, organization_id, request_key)


async def _arming_key(delivery: ProgressDelivery) -> tuple[RequestPrincipal, str] | None:
    """The organization key that armed this delivery, re-read now; None once it is revoked, expired or gone."""
    if delivery.initiated_by_api_key_id is None:
        return None
    token = await app.DATABASE.organizations.get_org_api_auth_token_by_id(
        delivery.organization_id, delivery.initiated_by_api_key_id
    )
    if token is None or not token.valid or (token.expires_at is not None and token.expires_at <= naive_utc_now()):
        return None
    profile = await app.AGENT_FUNCTION.resolve_api_key_profile(delivery.organization_id, token.id)
    principal = RequestPrincipal(
        delivery.organization_id,
        AuthKind.api_key,
        api_key_token_id=token.id,
        api_key_access_mode="full_org",
        api_key_name=profile.name if profile else None,
    )
    return principal, token.token


async def _refuse_once(
    delivery: ProgressDelivery, chat_id: str, messages: list[EmberChatMessage], content: str
) -> None:
    if _outcome_reasons(messages, EmberChatSender.PRODUCT, delivery.arm_id):
        return
    await app.DATABASE.workflow_params.create_ember_chat_message(
        organization_id=delivery.organization_id,
        workflow_copilot_chat_id=chat_id,
        sender=EmberChatSender.PRODUCT,
        content=content.format(workflow_run_group_id=delivery.workflow_run_group_id),
        turn_outcome=TurnOutcome(
            response_kind=ResponseKind.REFUSE,
            reason_code=CHECK_BACK_REFUSED_TERMINAL_REASON,
            terminal_reason=CHECK_BACK_REFUSED_TERMINAL_REASON,
            check_back_arm_id=delivery.arm_id,
        ),
    )


async def deliver_check_back(delivery: ProgressDelivery) -> None:
    """Open the due check-back's turn in the chat that set it; returning acknowledges the delivery."""
    try:
        await _deliver_check_back(delivery)
    except ProgressConsumerBusy:
        raise
    except Exception:
        if delivery.failure_count + 1 >= MAX_PROGRESS_DELIVERY_FAILURES:
            await _note_dropped(delivery)
        raise


async def _note_dropped(delivery: ProgressDelivery) -> None:
    try:
        await app.DATABASE.workflow_params.create_ember_chat_message(
            organization_id=delivery.organization_id,
            workflow_copilot_chat_id=delivery.consumer_key.removeprefix(CHECK_BACK_CONSUMER_PREFIX),
            sender=EmberChatSender.PRODUCT,
            content=CHECK_BACK_DROPPED_MESSAGE.format(
                workflow_run_group_id=delivery.workflow_run_group_id, failures=MAX_PROGRESS_DELIVERY_FAILURES
            ),
            turn_outcome=TurnOutcome(
                response_kind=ResponseKind.REFUSE,
                reason_code=CHECK_BACK_DROPPED_TERMINAL_REASON,
                terminal_reason=CHECK_BACK_DROPPED_TERMINAL_REASON,
                check_back_arm_id=delivery.arm_id,
            ),
        )
    except Exception:
        LOG.warning("Failed to record a dropped run group check-back", arm_id=delivery.arm_id, exc_info=True)


async def _deliver_check_back(delivery: ProgressDelivery) -> None:
    organization_id = delivery.organization_id
    chat_id = delivery.consumer_key.removeprefix(CHECK_BACK_CONSUMER_PREFIX)
    log = LOG.bind(
        arm_id=delivery.arm_id,
        workflow_copilot_chat_id=chat_id,
        workflow_run_group_id=delivery.workflow_run_group_id,
    )
    if not app.AGENT_FUNCTION.may_record_runs(organization_id):
        log.info("Run group check-back dropped: Ember is off for its organization")
        return
    chat = await app.DATABASE.workflow_params.get_ember_chat_by_id(
        organization_id=organization_id, workflow_copilot_chat_id=chat_id
    )
    organization = await app.DATABASE.organizations.get_organization(organization_id)
    if chat is None or organization is None or not delivery.consumer_key.startswith(CHECK_BACK_CONSUMER_PREFIX):
        log.info("Run group check-back dropped: its chat no longer exists")
        return
    messages = await app.DATABASE.workflow_params.get_ember_chat_messages(workflow_copilot_chat_id=chat_id)
    if _outcome_reasons(messages, EmberChatSender.AI, delivery.arm_id) - _UNDELIVERED_TERMINAL_REASONS:
        log.info("Run group check-back already delivered")
        return
    arming_key: str | None = None
    if delivery.initiated_by_user_id is None:
        arming = await _arming_key(delivery)
        if arming is None:
            # A key id never becomes valid again, so this refusal is final.
            await _refuse_once(delivery, chat_id, messages, CHECK_BACK_KEY_INVALID_MESSAGE)
            log.info("Run group check-back dropped: the organization key that set it is no longer valid")
            return
        principal: RequestPrincipal | None = arming[0]
        arming_key = arming[1]
    else:
        principal = await app.AGENT_FUNCTION.ember_check_back_principal(organization_id, delivery.initiated_by_user_id)
    if principal is not None:
        bind_rebuilt_principal(principal)
    if principal is None or not await _authorized(principal, chat_id):
        await _refuse_once(delivery, chat_id, messages, CHECK_BACK_REFUSED_MESSAGE)
        log.info(
            "Run group check-back waits: its setter could not be confirmed to edit this workflow and read its runs"
        )
        # Access can be restored, so this releases without counting toward the engine's drop.
        raise ProgressConsumerBusy
    # A turn starts only while no chat on this workflow holds a live-looking turn, so each chat's stale markers go.
    for workflow_chat in await app.DATABASE.workflow_params.get_ember_chats_with_pending_turns(
        organization_id, chat.workflow_permanent_id
    ):
        await _reconcile_interrupted_ember_turns(workflow_chat, organization_id)
    # A key per claim, so a retry after an interrupted turn is not refused as a replay of it.
    idempotency_key = f"{delivery.arm_id}:{delivery.claim_token}"
    cancel_token = uuid4().hex
    chat_request = EmberChatRequest(
        workflow_permanent_id=chat.workflow_permanent_id,
        workflow_id="",
        workflow_copilot_chat_id=chat_id,
        message=CHECK_BACK_TURN_MESSAGE.format(workflow_run_group_id=delivery.workflow_run_group_id),
        workflow_yaml="",
        product_action="check_back",
        check_back_workflow_run_group_id=delivery.workflow_run_group_id,
        check_back_arm_id=delivery.arm_id,
        refuse_if_turn_running=True,
        cancel_token=cancel_token,
        keep_pending_proposal=True,
        idempotency_key=idempotency_key,
        supports_account_group_card=True,
    )
    if not await app.DATABASE.workflow_run_groups.renew_progress(
        delivery, workflow_run_group_service.PROGRESS_CLAIM_LEASE
    ):
        log.info("Run group check-back dropped: its arm was replaced or claimed again")
        return
    log.info("Opening a run group check-back turn")
    stream = DroppedEventStream()
    turn_error: Exception | None = None
    try:
        hold_context_to_us_only(organization)
        await run_ember_turn(
            chat_request,
            organization,
            stream,
            resolve_api_key=lambda: _resolve_api_key(principal, organization_id, arming_key),
            request_started_at=time.monotonic(),
        )
    except HTTPException as e:
        if e.status_code == status.HTTP_409_CONFLICT:
            stream.refused = True
        else:
            turn_error = e
    except Exception as e:
        turn_error = e
    if stream.refused:
        log.info("Run group check-back waits for a turn running on its workflow")
        raise ProgressConsumerBusy
    # Every writer of this turn's rows, the reconcile included, stamps the request's cancel token on its outcome.
    reasons = {
        message.turn_outcome.terminal_reason
        for message in await app.DATABASE.workflow_params.get_ember_chat_messages(workflow_copilot_chat_id=chat_id)
        if message.sender == EmberChatSender.AI
        and message.turn_outcome is not None
        and message.turn_outcome.request_cancel_token == cancel_token
    }
    if reasons - _UNDELIVERED_TERMINAL_REASONS:
        log.info("Run group check-back delivered")
        return
    if reasons & _FAILED_TERMINAL_REASONS:
        raise CheckBackTurnFailed(f"the check-back turn ended with {sorted(r for r in reasons if r)}") from turn_error
    task = asyncio.current_task()
    if reasons or (task is not None and task.cancelling()):
        log.info("Run group check-back left due: its turn was interrupted or canceled")
        raise ProgressConsumerBusy
    current = await app.DATABASE.workflow_params.get_ember_chat_by_id(
        organization_id=organization_id, workflow_copilot_chat_id=chat_id
    )
    # A turn stopped before it saved an outcome keeps its marker, and the next delivery's reconcile records one.
    if current is not None and any(turn.cancel_token == cancel_token for turn in current.pending_turns.values()):
        log.info("Run group check-back left due: its turn stopped before saving an outcome")
        raise ProgressConsumerBusy
    raise CheckBackTurnFailed("the check-back turn saved no outcome") from turn_error


def register_check_back_consumer() -> None:
    workflow_run_group_service.progress_hook = deliver_check_back


async def run_check_back_delivery_loop() -> None:
    while True:
        try:
            await workflow_run_group_service.deliver_due_progress()
        except Exception:
            LOG.exception("Run group check-back delivery sweep failed")
        await asyncio.sleep(workflow_run_group_service.RECOVERY_INTERVAL_SECONDS)

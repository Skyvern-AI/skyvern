"""Tests for the copilot mid-build credential pause-and-wait (SKY-12138).

Covers:

- ``credential_pause_reason`` fires only on the three typed mid-build signals.
- ``maybe_credential_pause``'s waiter: connect mutates ``RequestPolicy`` and
  resolves, skip leaves the policy untouched, timeout/disconnect/no-cache
  degrade to None without sending a frame, an invalid/foreign credential id
  degrades rather than crashing, and CancelledError always propagates.
- ``run_with_enforcement`` loop integration: a typed signal at finalize sends
  exactly one ``credential_required`` frame and re-enters the loop with the
  resume message, instead of returning on the first finalize.
- Pause time is credited back against ``TOTAL_TIMEOUT_SECONDS`` so a slow
  pause doesn't trip the total-timeout on the resumed iteration.
- The one-pause-per-turn latch and kill-switch-off parity.
- The ``/workflow/copilot/credential-response`` route's validation and TTL.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import time
from collections.abc import Awaitable, Callable, Iterator
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone, tzinfo
from itertools import count
from types import SimpleNamespace
from typing import Any, Literal
from unittest.mock import AsyncMock, MagicMock

import pytest
import structlog
from agents import RunConfig
from agents.tool_context import ToolContext
from fastapi import BackgroundTasks, HTTPException, status
from pydantic import TypeAdapter
from structlog.testing import capture_logs

from skyvern.cli.core.browser_ops import get_observe_document_id
from skyvern.config import settings
from skyvern.exceptions import HttpException as VaultHttpException
from skyvern.forge import app
from skyvern.forge.agent_functions import AgentFunction
from skyvern.forge.sdk.cache.base import NoopLock
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.core.event_source_stream import EventSourceStream
from skyvern.forge.sdk.core.skyvern_context import SkyvernContext
from skyvern.forge.sdk.db.exceptions import CredentialSitesChangedError
from skyvern.forge.sdk.ember import credential_pause as credential_pause_module
from skyvern.forge.sdk.ember import credential_resolution
from skyvern.forge.sdk.ember import enforcement as enforcement_module
from skyvern.forge.sdk.ember import human_input_wait as human_input_wait_module
from skyvern.forge.sdk.ember import one_time_code_entry as one_time_code_entry_module
from skyvern.forge.sdk.ember import tools as tools_module
from skyvern.forge.sdk.ember.agent import (
    _finalize_result_with_blocker_override,
    _make_agent_result,
    _turn_credential_prompt_reason,
)
from skyvern.forge.sdk.ember.agent_context import CredentialOriginRecovery, CredentialOriginRecoveryState
from skyvern.forge.sdk.ember.blocker_signal import (
    CREDENTIAL_ORIGIN_RECOVERY_DECLINED_REASON_CODE,
    CREDENTIAL_ORIGIN_RECOVERY_PENDING_REASON_CODE,
    EmberToolBlockerSignal,
)
from skyvern.forge.sdk.ember.config import BlockAuthoringPolicy, EmberConfig
from skyvern.forge.sdk.ember.context import (
    AgentResult,
    ApprovedCredential,
    EmberContext,
    ProposedCredential,
    StructuredContext,
    TurnNarrativePayload,
    record_approved_credentials_in_global_llm_context,
)
from skyvern.forge.sdk.ember.credential_generation import SAFE_SYMBOLS, generate_registration_password
from skyvern.forge.sdk.ember.credential_pause import (
    CredentialPauseRejection,
    CredentialPauseResolution,
    _decode_active_pause,
    _encode_active_pause,
    _encode_record,
    await_pending_credential_pause,
    claim_credential_generation,
    credential_pause_active_key,
    credential_response_cache_key,
    encode_credential_response,
    maybe_credential_pause,
    resolve_credential_pause,
)
from skyvern.forge.sdk.ember.diagnosis_repair_contract import (
    DiagnosisFailureType,
    DiagnosisInput,
    DiagnosisRepairContract,
    DiagnosisResult,
    RepairDecision,
    RepairNextAction,
    RepairRootCauseIdentity,
    VerificationResult,
)
from skyvern.forge.sdk.ember.enforcement import (
    NUDGE_SENTINEL,
    _elapsed_run_seconds,
    enforcement_decision,
    run_with_enforcement,
)
from skyvern.forge.sdk.ember.hooks import EmberRunHooks
from skyvern.forge.sdk.ember.human_input_wait import (
    CHARGED_WAIT_BACKSTOP_GRACE_SECONDS,
    HumanInputWait,
    pause_human_input,
)
from skyvern.forge.sdk.ember.narration import NarratorState, build_tool_call_activity
from skyvern.forge.sdk.ember.request_policy import (
    CREDENTIAL_BINDING_FACTS,
    RequestPolicy,
    _seed_prior_approved_credentials,
    _seed_proposed_credential,
)
from skyvern.forge.sdk.ember.tools import credential_fill as credential_fill_module
from skyvern.forge.sdk.ember.tools._shared import TOTAL_TIMEOUT_SECONDS, _ember_seconds_remaining
from skyvern.forge.sdk.ember.tools.credential_fill import _request_credential
from skyvern.forge.sdk.ember.tools.guardrails import _authority_tool_error
from skyvern.forge.sdk.ember.tools.scouting import _clean_element_fingerprint, _element_fingerprint_expression
from skyvern.forge.sdk.ember.turn_origin import TurnOrigin
from skyvern.forge.sdk.encrypt import Encryptor
from skyvern.forge.sdk.encrypt.bootstrap import create_aes_gcm_encryptor
from skyvern.forge.sdk.forge_log import setup_logger
from skyvern.forge.sdk.routes import ember as ember_routes
from skyvern.forge.sdk.routes.ember import (
    EmberCredentialResponseRequest,
    ember_credential_generate,
    ember_credential_response,
)
from skyvern.forge.sdk.schemas.credentials import (
    CreateCredentialRequest,
    Credential,
    CredentialItem,
    CredentialType,
    CredentialVaultType,
    PasswordCredential,
    TotpType,
)
from skyvern.forge.sdk.schemas.email_forwarding import ManagedAddressSetup
from skyvern.forge.sdk.schemas.ember import (
    CredentialRegistration,
    EmberCredentialGenerateRequest,
    EmberCredentialGenerateResult,
    EmberCredentialPauseResolvedUpdate,
    EmberCredentialRegistration,
    EmberCredentialRequiredUpdate,
    EmberCredentialResponseResult,
    EmberStreamMessageType,
)
from skyvern.forge.sdk.schemas.ember_turn_outcome import ResponseKind, TurnOutcome
from skyvern.forge.sdk.workflow import runtime_secret_bridge
from skyvern.forge.sdk.workflow.code_block_steps import CREDENTIAL_FILL_TOOL_NAME
from skyvern.forge.sdk.workflow.models.credential_release import saved_site_urls
from skyvern.utils.secret_scrub import clear_session_scrub_values, read_session_scrub_values
from tests.unit.conftest import chromium_context, make_ember_context, requires_chromium
from tests.unit.ember_test_helpers import make_missing_credential_ask_contract, wire_credential_vault
from tests.unit.scoped_asyncio import ScopedAsyncio
from tests.unit.scoped_time import ScopedTime
from tests.unit.test_ember_make_agent_result_backfill import _payload as _backfill_payload


@pytest.fixture(autouse=True)
def _sequential_resume_tokens(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each card gets tok-1, tok-2, ... so a test can pre-seed the answer for the card it expects."""
    tokens = (f"tok-{n}" for n in count(1))
    monkeypatch.setattr(credential_pause_module, "_new_resume_token", lambda: next(tokens))
    monkeypatch.setattr(
        app.AGENT_FUNCTION, "ember_credential_pause_cache", AgentFunction().ember_credential_pause_cache
    )


class _CardClock:
    """credential_pause's monotonic and wall clocks, moved only by its own poll sleeps, so an unanswered card
    reaches its deadline without the test waiting it out."""

    def __init__(self) -> None:
        self._monotonic = 0.0
        self._wall = datetime.now(timezone.utc)

    def monotonic(self) -> float:
        return self._monotonic

    def now(self, tz: tzinfo) -> datetime:
        return self._wall.astimezone(tz)

    fromisoformat = staticmethod(datetime.fromisoformat)

    async def sleep(self, seconds: float) -> None:
        self._monotonic += seconds
        self._wall += timedelta(seconds=seconds)
        await asyncio.sleep(0)


@pytest.fixture
def card_clock(monkeypatch: pytest.MonkeyPatch) -> _CardClock:
    clock = _CardClock()
    monkeypatch.setattr(credential_pause_module, "time", SimpleNamespace(monotonic=clock.monotonic))
    monkeypatch.setattr(credential_pause_module, "datetime", clock)
    monkeypatch.setattr(credential_pause_module, "asyncio", ScopedAsyncio(sleep=clock.sleep))
    return clock


def _repair_contract(
    next_action: Any,
    failure_type: Any = DiagnosisFailureType.UNKNOWN,
    categories: tuple[str, ...] = ("CREDENTIAL_ERROR",),
) -> DiagnosisRepairContract:
    return DiagnosisRepairContract(
        diagnosis_input=DiagnosisInput(source_tool="update_and_run_blocks"),
        diagnosis_result=DiagnosisResult(
            suspected_failure_type=failure_type,
            root_cause_identity=RepairRootCauseIdentity(failure_categories=categories),
        ),
        repair_decision=RepairDecision(next_action=next_action),
        verification_result=VerificationResult(),
    )


def _make_credential(credential_id: str = "cred_1", name: str = "Example Login") -> Credential:
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    return Credential(
        credential_id=credential_id,
        organization_id="org-1",
        name=name,
        vault_type=CredentialVaultType.SKYVERN,
        item_id="item_1",
        credential_type=CredentialType.PASSWORD,
        username="user@example.com",
        card_last4=None,
        card_brand=None,
        created_at=now,
        modified_at=now,
    )


class _FakeCache:
    """Minimal in-memory double of the ``get`` / ``set`` / ``get_lock`` surface of app.CACHE.

    ``is_shared = True`` by default (stands in for Redis); flip an instance's
    to False to simulate a LocalCache-shaped non-shared cache.
    """

    is_shared = True

    def __init__(self) -> None:
        self.store: dict[str, Any] = {}
        self.set_calls: list[tuple[str, Any, Any]] = []

    async def get(self, key: str) -> Any:
        return self.store.get(key)

    async def set(self, key: str, value: Any, ex: Any = None) -> None:
        self.store[key] = value
        self.set_calls.append((key, value, ex))

    def get_lock(self, lock_name: str, blocking_timeout: int = 5, timeout: int = 10) -> NoopLock:
        return NoopLock(lock_name, blocking_timeout, timeout)


def _seed_active_pause(
    cache: _FakeCache,
    org: str,
    chat: str,
    turn: str,
    token: str,
    *,
    expires_at: datetime | None = None,
) -> None:
    """Write a pending active-pause record the way maybe_credential_pause would."""
    cache.store[credential_pause_active_key(org, chat, turn)] = _encode_active_pause(
        token, expires_at or (datetime.now(timezone.utc) + timedelta(minutes=5))
    )


def _make_stream(*, disconnected: bool = False) -> MagicMock:
    stream = MagicMock()
    stream.send = AsyncMock(return_value=True)
    stream.is_disconnected = AsyncMock(return_value=disconnected)
    return stream


def _fake_result() -> MagicMock:
    result = MagicMock()
    result.final_output = "Done."
    result.new_items = []
    result.to_input_list.return_value = []
    return result


# ---------------------------------------------------------------------------
# 1 - credential_pause_reason detector
# ---------------------------------------------------------------------------


def test_reason_fires_on_missing_credential_run_failure() -> None:
    ctx = SimpleNamespace(
        latest_diagnosis_repair_contract=_repair_contract(
            RepairNextAction.ASK, DiagnosisFailureType.MISSING_CREDENTIAL_OR_INIT
        ),
    )
    assert credential_pause_module.credential_pause_reason(ctx) == "missing_credential_run_failure"


def test_reason_does_not_fire_when_ask_is_for_a_different_failure_type() -> None:
    ctx = SimpleNamespace(
        latest_diagnosis_repair_contract=_repair_contract(RepairNextAction.ASK, DiagnosisFailureType.UNKNOWN),
    )
    assert credential_pause_module.credential_pause_reason(ctx) is None


def test_reason_ignores_missing_credential_or_init_when_not_categorized_as_credential_error() -> None:
    """MISSING_CREDENTIAL_OR_INIT also covers param-binding/lookup failures; only the
    CREDENTIAL_ERROR category should preempt with a card that can't unblock those."""
    ctx = SimpleNamespace(
        latest_diagnosis_repair_contract=_repair_contract(
            RepairNextAction.ASK,
            DiagnosisFailureType.MISSING_CREDENTIAL_OR_INIT,
            categories=("PARAMETER_BINDING_ERROR",),
        ),
    )
    assert credential_pause_module.credential_pause_reason(ctx) is None


def test_reason_none_when_no_signals_present() -> None:
    ctx = make_ember_context()
    assert credential_pause_module.credential_pause_reason(ctx) is None


# ---------------------------------------------------------------------------
# 2 - maybe_credential_pause waiter
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_connected_action_mutates_policy_and_resolves(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = make_ember_context()
    ctx.organization_id = "org-1"
    ctx.turn_id = "turn-1"
    ctx.client_supports_credential_pause = True
    ctx.workflow_copilot_chat_id = "chat-1"
    ctx.latest_diagnosis_repair_contract = make_missing_credential_ask_contract()
    ctx.request_policy = RequestPolicy()
    ctx.narrator_state = NarratorState()
    ctx.narrator_state.record_activity(
        build_tool_call_activity("run_blocks_and_collect_debug", 0, "call-run", timestamp=datetime.now(timezone.utc))
    )

    cache = _FakeCache()
    cache.store[credential_response_cache_key("org-1", "chat-1", "turn-1")] = encode_credential_response(
        "connected", "cred_1", "tok-1"
    )
    monkeypatch.setattr(credential_pause_module.app._inst, "CACHE", cache, raising=False)
    credential = _make_credential()
    record_resume = AsyncMock()
    monkeypatch.setattr(
        credential_pause_module.app,
        "DATABASE",
        SimpleNamespace(
            credentials=SimpleNamespace(get_credentials_by_ids=AsyncMock(return_value=[credential])),
            workflow_params=SimpleNamespace(record_pending_ember_turn_credential_resume=record_resume),
        ),
    )
    monkeypatch.setattr(credential_pause_module, "CREDENTIAL_RESPONSE_POLL_SECONDS", 0.01)

    stream = _make_stream()
    config = EmberConfig(credential_pause_enabled=True, credential_pause_timeout_seconds=5)

    resume_msgs = await maybe_credential_pause(ctx, _fake_result(), stream, config)

    assert resume_msgs is not None
    # Reconcile measures abandonment from this stamp, so a resumed turn is not recovered as dead.
    record_resume.assert_awaited_with(organization_id="org-1", workflow_copilot_chat_id="chat-1", turn_id="turn-1")
    assert ctx.credential_pause_outcome == "connected"
    assert ctx.request_policy.resolved_credentials == [credential]
    assert ctx.request_policy.allow_run_blocks is True
    assert ctx.request_policy.clarification_reason == "none"
    assert ctx.request_policy.requires_user_clarification is False
    resume_text = resume_msgs[-1]["content"]
    assert resume_text.startswith(NUDGE_SENTINEL)
    assert "cred_1" in resume_text
    card, resolved = (call.args[0] for call in stream.send.await_args_list)
    assert card.type == EmberStreamMessageType.CREDENTIAL_REQUIRED
    # The card renders after the row that was newest when it was raised, live and after reload.
    assert card.anchor_tool_call_id == ctx.credential_pause_anchor_tool_call_id == "call-run"
    assert resolved.type == EmberStreamMessageType.CREDENTIAL_PAUSE_RESOLVED
    assert (resolved.resume_token, resolved.outcome, resolved.credential_id, resolved.name) == (
        card.resume_token,
        "connected",
        "cred_1",
        "Example Login",
    )


@pytest.mark.asyncio
async def test_resolved_frame_is_sent_promptly_after_the_response_write(monkeypatch: pytest.MonkeyPatch) -> None:
    cache = _FakeCache()
    ctx = _tool_ctx(monkeypatch, cache, poll_seconds=None)
    ctx.latest_diagnosis_repair_contract = make_missing_credential_ask_contract()

    card_sent = asyncio.Event()
    sent: list[tuple[float, EmberCredentialRequiredUpdate | EmberCredentialPauseResolvedUpdate]] = []

    async def _record_send(
        frame: EmberCredentialRequiredUpdate | EmberCredentialPauseResolvedUpdate,
    ) -> bool:
        sent.append((time.monotonic(), frame))
        card_sent.set()
        return True

    ctx.stream.send = AsyncMock(side_effect=_record_send)
    pause = asyncio.ensure_future(maybe_credential_pause(ctx, _fake_result(), ctx.stream, ctx.ember_config))

    await card_sent.wait()
    # Let the waiter pass its immediate first check and enter the poll sleep.
    await asyncio.sleep(0.05)
    card = sent[0][1]
    await resolve_credential_pause(
        cache,
        organization_id="org-1",
        workflow_copilot_chat_id="chat-1",
        turn_id="turn-1",
        resume_token=card.resume_token,
        action="skip",
        credential_id=None,
    )
    written_at = time.monotonic()
    await pause

    resolved_at, resolved = sent[-1]
    assert resolved.type == EmberStreamMessageType.CREDENTIAL_PAUSE_RESOLVED
    assert resolved_at - written_at < 1.0


@pytest.mark.asyncio
async def test_connected_action_unlatches_test_after_update_done(monkeypatch: pytest.MonkeyPatch) -> None:
    """The skipped run before the pause already stamped test_after_update_done=True;
    a connected resume must reset it so a reply that never re-runs the blocks still
    gets forced back through update_and_run_blocks by the post_update nudge."""
    ctx = make_ember_context()
    ctx.organization_id = "org-1"
    ctx.turn_id = "turn-1"
    ctx.client_supports_credential_pause = True
    ctx.workflow_copilot_chat_id = "chat-1"
    ctx.latest_diagnosis_repair_contract = make_missing_credential_ask_contract()
    ctx.request_policy = RequestPolicy()
    ctx.update_workflow_called = True
    ctx.test_after_update_done = True

    cache = _FakeCache()
    cache.store[credential_response_cache_key("org-1", "chat-1", "turn-1")] = encode_credential_response(
        "connected", "cred_1", "tok-1"
    )
    monkeypatch.setattr(credential_pause_module.app._inst, "CACHE", cache, raising=False)
    monkeypatch.setattr(
        credential_pause_module.app,
        "DATABASE",
        SimpleNamespace(
            credentials=SimpleNamespace(get_credentials_by_ids=AsyncMock(return_value=[_make_credential()]))
        ),
    )
    monkeypatch.setattr(credential_pause_module, "CREDENTIAL_RESPONSE_POLL_SECONDS", 0.01)

    resume_msgs = await maybe_credential_pause(
        ctx,
        _fake_result(),
        _make_stream(),
        EmberConfig(credential_pause_enabled=True, credential_pause_timeout_seconds=5),
    )

    assert resume_msgs is not None
    assert ctx.test_after_update_done is False


@pytest.mark.asyncio
async def test_skip_action_leaves_policy_untouched(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = make_ember_context()
    ctx.organization_id = "org-1"
    ctx.turn_id = "turn-2"
    ctx.client_supports_credential_pause = True
    ctx.workflow_copilot_chat_id = "chat-1"
    ctx.latest_diagnosis_repair_contract = make_missing_credential_ask_contract()
    ctx.request_policy = RequestPolicy()

    cache = _FakeCache()
    cache.store[credential_response_cache_key("org-1", "chat-1", "turn-2")] = encode_credential_response(
        "skip", None, "tok-1"
    )
    monkeypatch.setattr(credential_pause_module.app._inst, "CACHE", cache, raising=False)
    monkeypatch.setattr(credential_pause_module, "CREDENTIAL_RESPONSE_POLL_SECONDS", 0.01)

    stream = _make_stream()
    config = EmberConfig(credential_pause_enabled=True, credential_pause_timeout_seconds=5)

    resume_msgs = await maybe_credential_pause(ctx, _fake_result(), stream, config)

    assert resume_msgs is not None
    assert ctx.credential_pause_outcome == "skipped"
    assert ctx.request_policy.resolved_credentials == []
    assert ctx.request_policy == RequestPolicy()
    assert "chose not to connect a credential" in resume_msgs[-1]["content"]


@pytest.mark.asyncio
async def test_skip_clears_stale_last_test_ok_from_the_diagnosed_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """A missing_credential_run_failure pause means the diagnosed run left
    last_test_ok=False; skip must clear it or the resumed reply is intercepted
    by the generic failed-test nudge instead of honoring the skip decision."""
    ctx = make_ember_context()
    ctx.organization_id = "org-1"
    ctx.turn_id = "turn-skip-clears"
    ctx.client_supports_credential_pause = True
    ctx.workflow_copilot_chat_id = "chat-1"
    ctx.last_test_ok = False
    ctx.test_after_update_done = True
    ctx.latest_diagnosis_repair_contract = _repair_contract(
        RepairNextAction.ASK, DiagnosisFailureType.MISSING_CREDENTIAL_OR_INIT
    )
    ctx.request_policy = RequestPolicy()

    cache = _FakeCache()
    cache.store[credential_response_cache_key("org-1", "chat-1", "turn-skip-clears")] = encode_credential_response(
        "skip", None, "tok-1"
    )
    monkeypatch.setattr(credential_pause_module.app._inst, "CACHE", cache, raising=False)
    monkeypatch.setattr(credential_pause_module, "CREDENTIAL_RESPONSE_POLL_SECONDS", 0.01)

    stream = _make_stream()
    config = EmberConfig(credential_pause_enabled=True, credential_pause_timeout_seconds=5)

    resume_msgs = await maybe_credential_pause(ctx, _fake_result(), stream, config)

    assert resume_msgs is not None
    assert ctx.last_test_ok is None
    assert enforcement_decision(ctx, result=None, config=config) is None


@pytest.mark.asyncio
async def test_timeout_returns_none_and_marks_outcome(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = make_ember_context()
    ctx.client_supports_credential_pause = True
    ctx.latest_diagnosis_repair_contract = make_missing_credential_ask_contract()
    ctx.request_policy = RequestPolicy()

    cache = _FakeCache()  # never populated
    monkeypatch.setattr(credential_pause_module.app._inst, "CACHE", cache, raising=False)

    stream = _make_stream()
    config = EmberConfig(credential_pause_enabled=True, credential_pause_timeout_seconds=0)

    resume_msgs = await maybe_credential_pause(ctx, _fake_result(), stream, config)

    assert resume_msgs is None
    assert ctx.credential_pause_outcome == "timeout"
    assert ctx.ember_credential_pause_seconds >= 0.0


@pytest.mark.asyncio
async def test_response_racing_in_at_the_timeout_instant_is_rescued(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails on old code: resolve_credential_pause writes under a per-turn lock,
    but the timeout invalidate wrote the same active-pause key unlocked -- a
    response that lands in the same instant the waiter gives up would validate
    against the still-pending record (204 to the client) yet never get read,
    since the waiter already returned None. The invalidate must re-check under
    the same lock and use the response if one raced in, not silently drop it."""
    ctx = make_ember_context()
    ctx.organization_id = "org-1"
    ctx.turn_id = "turn-race"
    ctx.workflow_copilot_chat_id = "chat-1"
    ctx.client_supports_credential_pause = True
    ctx.latest_diagnosis_repair_contract = make_missing_credential_ask_contract()
    ctx.request_policy = RequestPolicy()

    cache = _FakeCache()
    monkeypatch.setattr(credential_pause_module.app._inst, "CACHE", cache, raising=False)

    async def fake_wait_races_in_a_response(
        response_key: str,
        ctx: EmberContext,
        stream: EventSourceStream,
        timeout_seconds: int,
        resume_token: str,
        *,
        cache: _FakeCache,
        watch_steer: bool = True,
        keep_missing_login: bool = False,
    ) -> None:
        # Simulates resolve_credential_pause's lock-protected write landing in
        # the same instant the waiter's own poll loop concludes None.
        cache.store[response_key] = encode_credential_response("skip", None, "tok-1")
        return None

    monkeypatch.setattr(credential_pause_module, "_wait_for_credential_response", fake_wait_races_in_a_response)

    stream = _make_stream()
    config = EmberConfig(credential_pause_enabled=True, credential_pause_timeout_seconds=5)

    resume_msgs = await maybe_credential_pause(ctx, _fake_result(), stream, config)

    assert resume_msgs is not None
    assert ctx.credential_pause_outcome == "skipped"


@pytest.mark.asyncio
async def test_client_disconnect_mid_wait_degrades_early(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = make_ember_context()
    ctx.client_supports_credential_pause = True
    ctx.latest_diagnosis_repair_contract = make_missing_credential_ask_contract()
    ctx.request_policy = RequestPolicy()

    cache = _FakeCache()  # never populated
    monkeypatch.setattr(credential_pause_module.app._inst, "CACHE", cache, raising=False)
    monkeypatch.setattr(credential_pause_module, "CREDENTIAL_RESPONSE_POLL_SECONDS", 0.01)

    stream = MagicMock()
    stream.send = AsyncMock(return_value=True)
    # Connected for the initial guard and the post-send re-check, gone by the first poll.
    stream.is_disconnected = AsyncMock(side_effect=[False, False, True])
    config = EmberConfig(credential_pause_enabled=True, credential_pause_timeout_seconds=30)

    start = time.monotonic()
    resume_msgs = await maybe_credential_pause(ctx, _fake_result(), stream, config)
    elapsed = time.monotonic() - start

    assert resume_msgs is None
    assert ctx.credential_pause_outcome == "timeout"
    assert elapsed < 1.0  # degraded on the first poll, not the full 30s timeout


@pytest.mark.asyncio
async def test_disconnect_racing_the_send_itself_declines_without_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails on old code: send() returns True even when the client is already
    gone (its own contract), so a disconnect that lands between the pre-send
    guard and delivery would otherwise wait out the full timeout for a card
    nobody ever saw, and land on 'timeout' instead of 'declined'."""
    ctx = make_ember_context()
    ctx.organization_id = "org-1"
    ctx.turn_id = "turn-race-send"
    ctx.workflow_copilot_chat_id = "chat-1"
    ctx.client_supports_credential_pause = True
    ctx.latest_diagnosis_repair_contract = make_missing_credential_ask_contract()
    ctx.request_policy = RequestPolicy()

    cache = _FakeCache()
    monkeypatch.setattr(credential_pause_module.app._inst, "CACHE", cache, raising=False)

    stream = MagicMock()
    stream.send = AsyncMock(return_value=True)
    # Connected for the pre-send guard, gone by the time send() returns.
    stream.is_disconnected = AsyncMock(side_effect=[False, True])
    config = EmberConfig(credential_pause_enabled=True, credential_pause_timeout_seconds=30)

    start = time.monotonic()
    resume_msgs = await maybe_credential_pause(ctx, _fake_result(), stream, config)
    elapsed = time.monotonic() - start

    assert resume_msgs is None
    assert ctx.credential_pause_outcome == "declined"
    assert elapsed < 1.0  # never entered the wait loop


@pytest.mark.asyncio
async def test_already_disconnected_before_send_declines_without_sending_a_frame(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The predictor (credential_pause_transport_ready) excludes the async-only
    disconnect check by design -- a client gone before the frame is even sent
    must latch and tag 'declined' (not 'timeout') so the caller can fall back
    to a normal nudge instead of treating this like a delivered-and-waited pause."""
    ctx = make_ember_context()
    ctx.client_supports_credential_pause = True
    ctx.latest_diagnosis_repair_contract = make_missing_credential_ask_contract()
    ctx.request_policy = RequestPolicy()

    cache = _FakeCache()
    monkeypatch.setattr(credential_pause_module.app._inst, "CACHE", cache, raising=False)

    stream = _make_stream(disconnected=True)
    config = EmberConfig(credential_pause_enabled=True, credential_pause_timeout_seconds=30)

    resume_msgs = await maybe_credential_pause(ctx, _fake_result(), stream, config)

    assert resume_msgs is None
    assert ctx.credential_pause_outcome == "declined"
    assert ctx.credential_pause_used is True
    stream.send.assert_not_called()


@pytest.mark.asyncio
async def test_disconnect_invalidates_the_active_pause_record(monkeypatch: pytest.MonkeyPatch) -> None:
    """A disconnect degrades well before expires_at; a late POST after the tab
    reconnects must be rejected instead of silently writing an unread response."""
    ctx = make_ember_context()
    ctx.organization_id = "org-1"
    ctx.turn_id = "turn-disconnect"
    ctx.workflow_copilot_chat_id = "chat-1"
    ctx.client_supports_credential_pause = True
    ctx.latest_diagnosis_repair_contract = make_missing_credential_ask_contract()
    ctx.request_policy = RequestPolicy()

    cache = _FakeCache()
    monkeypatch.setattr(credential_pause_module.app._inst, "CACHE", cache, raising=False)
    monkeypatch.setattr(credential_pause_module, "CREDENTIAL_RESPONSE_POLL_SECONDS", 0.01)

    stream = MagicMock()
    stream.send = AsyncMock(return_value=True)
    stream.is_disconnected = AsyncMock(side_effect=[False, True])
    config = EmberConfig(credential_pause_enabled=True, credential_pause_timeout_seconds=30)

    resume_msgs = await maybe_credential_pause(ctx, _fake_result(), stream, config)
    assert resume_msgs is None

    frame = stream.send.await_args_list[0].args[0]
    with pytest.raises(CredentialPauseRejection) as excinfo:
        await resolve_credential_pause(
            cache,
            organization_id="org-1",
            workflow_copilot_chat_id="chat-1",
            turn_id="turn-disconnect",
            resume_token=frame.resume_token,
            action="skip",
            credential_id=None,
        )
    assert excinfo.value.status_code == status.HTTP_409_CONFLICT


@pytest.mark.asyncio
async def test_no_cache_returns_none_without_sending_a_frame(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app._inst, "CACHE", None, raising=False)
    ctx = make_ember_context()
    ctx.client_supports_credential_pause = True
    ctx.latest_diagnosis_repair_contract = make_missing_credential_ask_contract()
    stream = _make_stream()
    config = EmberConfig(credential_pause_enabled=True)

    resume_msgs = await maybe_credential_pause(ctx, _fake_result(), stream, config)

    assert resume_msgs is None
    stream.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancelled_error_propagates_and_still_accumulates_pause_seconds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = make_ember_context()
    ctx.organization_id = "org-1"
    ctx.turn_id = "turn-cancel"
    ctx.workflow_copilot_chat_id = "chat-1"
    ctx.client_supports_credential_pause = True
    ctx.latest_diagnosis_repair_contract = make_missing_credential_ask_contract()
    ctx.request_policy = RequestPolicy()

    cache = _FakeCache()
    monkeypatch.setattr(credential_pause_module.app._inst, "CACHE", cache, raising=False)

    async def _raise_cancelled(*args: object, **kwargs: object) -> None:
        raise asyncio.CancelledError()

    monkeypatch.setattr(credential_pause_module.asyncio, "sleep", _raise_cancelled)

    stream = _make_stream()
    config = EmberConfig(credential_pause_enabled=True, credential_pause_timeout_seconds=30)

    with pytest.raises(asyncio.CancelledError):
        await maybe_credential_pause(ctx, _fake_result(), stream, config)

    assert ctx.ember_credential_pause_seconds > 0.0
    assert ctx.credential_pause_outcome is None  # neither timeout nor resolved path ran

    frame = stream.send.await_args_list[0].args[0]
    with pytest.raises(CredentialPauseRejection) as excinfo:
        await resolve_credential_pause(
            cache,
            organization_id="org-1",
            workflow_copilot_chat_id="chat-1",
            turn_id="turn-cancel",
            resume_token=frame.resume_token,
            action="skip",
            credential_id=None,
        )
    assert excinfo.value.status_code == status.HTTP_409_CONFLICT


@pytest.mark.asyncio
async def test_unexpected_error_in_waiter_also_invalidates_the_active_pause_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Not just CancelledError: any unexpected failure in the wait loop leaves the
    frame's resume token live client-side, so the record must be invalidated too."""
    ctx = make_ember_context()
    ctx.organization_id = "org-1"
    ctx.turn_id = "turn-crash"
    ctx.workflow_copilot_chat_id = "chat-1"
    ctx.client_supports_credential_pause = True
    ctx.latest_diagnosis_repair_contract = make_missing_credential_ask_contract()
    ctx.request_policy = RequestPolicy()

    cache = _FakeCache()
    monkeypatch.setattr(credential_pause_module.app._inst, "CACHE", cache, raising=False)

    async def _raise_runtime_error(*args: object, **kwargs: object) -> None:
        raise RuntimeError("cache connection reset")

    monkeypatch.setattr(credential_pause_module.asyncio, "sleep", _raise_runtime_error)

    stream = _make_stream()
    config = EmberConfig(credential_pause_enabled=True, credential_pause_timeout_seconds=30)

    with pytest.raises(RuntimeError):
        await maybe_credential_pause(ctx, _fake_result(), stream, config)

    frame = stream.send.await_args_list[0].args[0]
    with pytest.raises(CredentialPauseRejection) as excinfo:
        await resolve_credential_pause(
            cache,
            organization_id="org-1",
            workflow_copilot_chat_id="chat-1",
            turn_id="turn-crash",
            resume_token=frame.resume_token,
            action="skip",
            credential_id=None,
        )
    assert excinfo.value.status_code == status.HTTP_409_CONFLICT


@pytest.mark.asyncio
async def test_invalid_credential_id_degrades_instead_of_crashing(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = make_ember_context()
    ctx.organization_id = "org-1"
    ctx.turn_id = "turn-3"
    ctx.client_supports_credential_pause = True
    ctx.workflow_copilot_chat_id = "chat-1"
    ctx.latest_diagnosis_repair_contract = make_missing_credential_ask_contract()
    ctx.request_policy = RequestPolicy()

    cache = _FakeCache()
    cache.store[credential_response_cache_key("org-1", "chat-1", "turn-3")] = encode_credential_response(
        "connected", "cred_foreign", "tok-1"
    )
    monkeypatch.setattr(credential_pause_module.app._inst, "CACHE", cache, raising=False)
    monkeypatch.setattr(
        credential_pause_module.app,
        "DATABASE",
        SimpleNamespace(credentials=SimpleNamespace(get_credentials_by_ids=AsyncMock(return_value=[]))),
    )
    monkeypatch.setattr(credential_pause_module, "CREDENTIAL_RESPONSE_POLL_SECONDS", 0.01)

    stream = _make_stream()
    config = EmberConfig(credential_pause_enabled=True, credential_pause_timeout_seconds=1)

    resume_msgs = await maybe_credential_pause(ctx, _fake_result(), stream, config)

    assert resume_msgs is None
    assert ctx.credential_pause_outcome == "timeout"
    assert ctx.request_policy.resolved_credentials == []


@pytest.mark.asyncio
async def test_full_round_trip_binds_frame_token_to_active_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    """End-to-end: establishing the pause writes an active record + one-time token,
    the response endpoint resolves only with that token, and the resolved pause is
    consumed so a replay conflicts.
    """
    ctx = make_ember_context()
    ctx.organization_id = "org-1"
    ctx.turn_id = "turn-rt"
    ctx.workflow_copilot_chat_id = "chat-1"
    ctx.client_supports_credential_pause = True
    ctx.latest_diagnosis_repair_contract = make_missing_credential_ask_contract()
    ctx.request_policy = RequestPolicy()

    cache = _FakeCache()
    monkeypatch.setattr(credential_pause_module.app._inst, "CACHE", cache, raising=False)
    monkeypatch.setattr(credential_pause_module, "CREDENTIAL_RESPONSE_POLL_SECONDS", 0.01)

    stream = _make_stream()
    config = EmberConfig(credential_pause_enabled=True, credential_pause_timeout_seconds=5)
    active_key = credential_pause_active_key("org-1", "chat-1", "turn-rt")

    async def _respond_using_frame_token() -> None:
        # Read the one-time token exactly as the FE would from the frame, then resolve.
        for _ in range(2000):
            raw = await cache.get(active_key)
            record = json.loads(raw) if raw else None
            if record and record.get("status") == "pending":
                await resolve_credential_pause(
                    cache,
                    organization_id="org-1",
                    workflow_copilot_chat_id="chat-1",
                    turn_id="turn-rt",
                    resume_token=record["resume_token"],
                    action="skip",
                    credential_id=None,
                )
                return
            await asyncio.sleep(0.001)

    responder = asyncio.ensure_future(_respond_using_frame_token())
    try:
        resume_msgs = await maybe_credential_pause(ctx, _fake_result(), stream, config)
    finally:
        await responder

    assert resume_msgs is not None
    assert ctx.credential_pause_outcome == "skipped"
    frame = stream.send.await_args_list[0].args[0]
    assert frame.resume_token

    with pytest.raises(CredentialPauseRejection) as excinfo:
        await resolve_credential_pause(
            cache,
            organization_id="org-1",
            workflow_copilot_chat_id="chat-1",
            turn_id="turn-rt",
            resume_token=frame.resume_token,
            action="skip",
            credential_id=None,
        )
    assert excinfo.value.status_code == status.HTTP_409_CONFLICT


# ---------------------------------------------------------------------------
# 5 - one-pause-per-turn latch / 6 - kill-switch-off parity
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_latch_prevents_second_pause_this_turn() -> None:
    ctx = make_ember_context()
    ctx.credential_pause_used = True
    ctx.client_supports_credential_pause = True
    ctx.latest_diagnosis_repair_contract = make_missing_credential_ask_contract()
    ctx.request_policy = RequestPolicy()
    stream = _make_stream()
    config = EmberConfig(credential_pause_enabled=True)

    resume_msgs = await maybe_credential_pause(ctx, _fake_result(), stream, config)

    assert resume_msgs is None
    stream.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_kill_switch_off_returns_none_without_touching_cache_or_stream() -> None:
    ctx = make_ember_context()
    ctx.client_supports_credential_pause = True
    ctx.latest_diagnosis_repair_contract = make_missing_credential_ask_contract()
    ctx.request_policy = RequestPolicy()
    stream = _make_stream()
    config = EmberConfig(credential_pause_enabled=False)

    resume_msgs = await maybe_credential_pause(ctx, _fake_result(), stream, config)

    assert resume_msgs is None
    stream.send.assert_not_awaited()
    stream.is_disconnected.assert_not_awaited()


# ---------------------------------------------------------------------------
# 3 - run_with_enforcement loop integration (regression pin)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_loop_pauses_at_finalize_and_resumes_same_turn(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails on old code: without the pause hook this returns on the first finalize."""
    ctx = make_ember_context()
    ctx.organization_id = "org-1"
    ctx.turn_id = "turn-loop"
    ctx.client_supports_credential_pause = True
    ctx.workflow_copilot_chat_id = "chat-1"
    ctx.latest_diagnosis_repair_contract = make_missing_credential_ask_contract()
    ctx.request_policy = RequestPolicy()

    cache = _FakeCache()
    cache.store[credential_response_cache_key("org-1", "chat-1", "turn-loop")] = encode_credential_response(
        "skip", None, "tok-1"
    )
    monkeypatch.setattr(credential_pause_module.app._inst, "CACHE", cache, raising=False)
    monkeypatch.setattr(credential_pause_module, "CREDENTIAL_RESPONSE_POLL_SECONDS", 0.01)

    stream = _make_stream()
    fake_result = _fake_result()
    calls: list[dict[str, Any]] = []

    def fake_run_streamed(*args: Any, **kwargs: Any) -> Any:
        calls.append(kwargs)
        return fake_result

    async def fake_stream_to_sse(result: Any, s: Any, c: Any) -> None:
        return None

    monkeypatch.setattr("skyvern.forge.sdk.ember.enforcement.Runner.run_streamed", fake_run_streamed)
    monkeypatch.setattr("skyvern.forge.sdk.ember.streaming_adapter.stream_to_sse", fake_stream_to_sse)

    config = EmberConfig(credential_pause_enabled=True, credential_pause_timeout_seconds=5)

    returned = await run_with_enforcement(
        agent=MagicMock(),
        initial_input="hello",
        ctx=ctx,
        stream=stream,
        run_config=RunConfig(),
        ember_config=config,
    )

    assert returned is fake_result
    assert len(calls) == 2, "second Runner invocation must happen after the pause resumes"
    second_call_input = calls[1]["input"]
    assert any(NUDGE_SENTINEL in item.get("content", "") for item in second_call_input)
    assert ctx.credential_pause_used is True
    frame_types = [call.args[0].type for call in stream.send.await_args_list]
    assert frame_types.count(EmberStreamMessageType.CREDENTIAL_REQUIRED) == 1


def test_elapsed_run_seconds_subtracts_pause_time() -> None:
    ctx = SimpleNamespace(ember_credential_pause_seconds=50.0)
    start_time = time.monotonic() - 60.0

    elapsed = _elapsed_run_seconds(ctx, start_time)

    assert 9.0 < elapsed < 11.0


@pytest.mark.asyncio
async def test_paused_loop_does_not_trip_total_timeout_on_resume(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails on old code: a slow pause would consume the turn's timeout budget.

    The turn clock is fake, so non-pause work costs nothing and the three values that must stay ordered are exact:
    TOTAL_TIMEOUT_SECONDS < pause < credential_pause_timeout_seconds.
    """
    monkeypatch.setattr("skyvern.forge.sdk.ember.enforcement.TOTAL_TIMEOUT_SECONDS", 4.0)
    turn_time = ScopedTime()
    turn_time.now = 1000.0
    for module in (enforcement_module, human_input_wait_module, credential_pause_module):
        monkeypatch.setattr(module, "time", turn_time)

    async def advance_turn_clock(seconds: float) -> None:
        turn_time.now += seconds
        await asyncio.sleep(0)

    monkeypatch.setattr(credential_pause_module, "asyncio", ScopedAsyncio(sleep=advance_turn_clock))

    ctx = make_ember_context()
    ctx.organization_id = "org-1"
    ctx.turn_id = "turn-credit"
    ctx.client_supports_credential_pause = True
    ctx.workflow_copilot_chat_id = "chat-1"
    ctx.latest_diagnosis_repair_contract = make_missing_credential_ask_contract()
    ctx.request_policy = RequestPolicy()

    cache = _FakeCache()
    monkeypatch.setattr(credential_pause_module.app._inst, "CACHE", cache, raising=False)
    monkeypatch.setattr(credential_pause_module, "CREDENTIAL_RESPONSE_POLL_SECONDS", 0.5)

    async def _populate_after_first_poll() -> None:
        for _ in range(100_000):
            if turn_time.now >= 1004.5:
                break
            await asyncio.sleep(0)
        else:
            raise AssertionError("the pause never advanced the turn clock")
        cache.store[credential_response_cache_key("org-1", "chat-1", "turn-credit")] = encode_credential_response(
            "skip", None, "tok-1"
        )

    stream = _make_stream()
    fake_result = _fake_result()
    calls: list[dict[str, Any]] = []

    def fake_run_streamed(*args: Any, **kwargs: Any) -> Any:
        calls.append(kwargs)
        return fake_result

    async def fake_stream_to_sse(result: Any, s: Any, c: Any) -> None:
        return None

    monkeypatch.setattr("skyvern.forge.sdk.ember.enforcement.Runner.run_streamed", fake_run_streamed)
    monkeypatch.setattr("skyvern.forge.sdk.ember.streaming_adapter.stream_to_sse", fake_stream_to_sse)

    config = EmberConfig(credential_pause_enabled=True, credential_pause_timeout_seconds=30)

    populate_task = asyncio.ensure_future(_populate_after_first_poll())
    try:
        returned = await run_with_enforcement(
            agent=MagicMock(),
            initial_input="hello",
            ctx=ctx,
            stream=stream,
            run_config=RunConfig(),
            ember_config=config,
        )
    finally:
        await populate_task

    assert returned is fake_result
    assert len(calls) == 2, "pause time must be credited so the resumed iteration isn't timed out"
    assert ctx.ember_total_timeout_exceeded is False


# ---------------------------------------------------------------------------
# 7 - /workflow/copilot/credential-response route
# ---------------------------------------------------------------------------


def _response_request(
    *,
    turn_id: str = "turn-1",
    chat_id: str = "chat-1",
    resume_token: str = "tok-1",
    action: str = "skip",
    credential_id: str | None = None,
) -> EmberCredentialResponseRequest:
    return EmberCredentialResponseRequest(
        turn_id=turn_id,
        workflow_copilot_chat_id=chat_id,
        resume_token=resume_token,
        action=action,  # type: ignore[arg-type]
        credential_id=credential_id,
    )


@pytest.mark.asyncio
async def test_route_503_when_cache_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(app._inst, "CACHE", None, raising=False)
    organization = SimpleNamespace(organization_id="org-1")

    with pytest.raises(HTTPException) as excinfo:
        await ember_credential_response(_response_request(action="skip"), organization=organization)
    assert excinfo.value.status_code == status.HTTP_503_SERVICE_UNAVAILABLE


@pytest.mark.asyncio
async def test_route_writes_flag_for_skip_without_credential_id(monkeypatch: pytest.MonkeyPatch) -> None:
    cache = _FakeCache()
    _seed_active_pause(cache, "org-1", "chat-1", "turn-1", "tok-1")
    monkeypatch.setattr(app._inst, "CACHE", cache, raising=False)
    organization = SimpleNamespace(organization_id="org-1")

    result = await ember_credential_response(_response_request(action="skip"), organization=organization)

    assert result.result == "accepted"
    expected_key = credential_response_cache_key("org-1", "chat-1", "turn-1")
    assert cache.store[expected_key] == encode_credential_response("skip", None, "tok-1")
    response_set = next(call for call in cache.set_calls if call[0] == expected_key)
    assert response_set[1] == encode_credential_response("skip", None, "tok-1")
    assert response_set[2] == timedelta(seconds=settings.EMBER_CREDENTIAL_PAUSE_TIMEOUT_SECONDS + 300)


@pytest.mark.asyncio
async def test_route_422_when_connected_without_credential_id(monkeypatch: pytest.MonkeyPatch) -> None:
    cache = _FakeCache()
    _seed_active_pause(cache, "org-1", "chat-1", "turn-1", "tok-1")
    monkeypatch.setattr(app._inst, "CACHE", cache, raising=False)
    organization = SimpleNamespace(organization_id="org-1")

    with pytest.raises(HTTPException) as excinfo:
        await ember_credential_response(_response_request(action="connected"), organization=organization)
    assert excinfo.value.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert cache.set_calls == []


@pytest.mark.asyncio
async def test_route_404_when_credential_unknown_or_foreign_org(monkeypatch: pytest.MonkeyPatch) -> None:
    cache = _FakeCache()
    _seed_active_pause(cache, "org-1", "chat-1", "turn-1", "tok-1")
    monkeypatch.setattr(app._inst, "CACHE", cache, raising=False)
    monkeypatch.setattr(
        app,
        "DATABASE",
        SimpleNamespace(credentials=SimpleNamespace(get_credentials_by_ids=AsyncMock(return_value=[]))),
    )
    organization = SimpleNamespace(organization_id="org-1")

    with pytest.raises(HTTPException) as excinfo:
        await ember_credential_response(
            _response_request(action="connected", credential_id="cred_other_org"),
            organization=organization,
        )
    assert excinfo.value.status_code == status.HTTP_404_NOT_FOUND
    assert cache.set_calls == []


@pytest.mark.asyncio
async def test_route_404_when_connected_credential_is_in_a_hidden_folder(monkeypatch: pytest.MonkeyPatch) -> None:
    cache = _FakeCache()
    _seed_active_pause(cache, "org-1", "chat-1", "turn-1", "tok-1")
    monkeypatch.setattr(app, "CACHE", cache, raising=False)
    credential_lookup = AsyncMock(return_value=[])
    monkeypatch.setattr(
        app, "DATABASE", SimpleNamespace(credentials=SimpleNamespace(get_credentials_by_ids=credential_lookup))
    )
    monkeypatch.setattr(
        credential_resolution, "credential_folder_ids_for_current_request", AsyncMock(return_value={"folder_visible"})
    )
    organization = SimpleNamespace(organization_id="org-1")

    with pytest.raises(HTTPException) as excinfo:
        await ember_credential_response(
            _response_request(action="connected", credential_id="cred_hidden"),
            organization=organization,
        )

    assert excinfo.value.status_code == status.HTTP_404_NOT_FOUND
    credential_lookup.assert_awaited_once_with(
        ["cred_hidden"],
        organization_id="org-1",
        allowed_folder_ids={"folder_visible"},
        include_deleted=False,
    )
    assert cache.set_calls == []


@pytest.mark.asyncio
async def test_route_writes_flag_for_connected_with_valid_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    cache = _FakeCache()
    _seed_active_pause(cache, "org-1", "chat-1", "turn-1", "tok-1")
    monkeypatch.setattr(app._inst, "CACHE", cache, raising=False)
    monkeypatch.setattr(
        app,
        "DATABASE",
        SimpleNamespace(
            credentials=SimpleNamespace(get_credentials_by_ids=AsyncMock(return_value=[_make_credential()]))
        ),
    )
    organization = SimpleNamespace(organization_id="org-1")

    result = await ember_credential_response(
        _response_request(action="connected", credential_id="cred_1"),
        organization=organization,
    )

    assert result.result == "accepted"
    expected_key = credential_response_cache_key("org-1", "chat-1", "turn-1")
    assert cache.store[expected_key] == encode_credential_response("connected", "cred_1", "tok-1")


@pytest.mark.asyncio
async def test_route_404_when_no_active_pause_record(monkeypatch: pytest.MonkeyPatch) -> None:
    """A valid-looking token can't resolve a turn that was never paused."""
    cache = _FakeCache()  # no active-pause record seeded
    monkeypatch.setattr(app._inst, "CACHE", cache, raising=False)
    organization = SimpleNamespace(organization_id="org-1")

    with pytest.raises(HTTPException) as excinfo:
        await ember_credential_response(_response_request(action="skip"), organization=organization)
    assert excinfo.value.status_code == status.HTTP_404_NOT_FOUND
    assert credential_response_cache_key("org-1", "chat-1", "turn-1") not in cache.store


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("wrong_field", "expected_status"),
    [
        ({"resume_token": "tok-wrong"}, status.HTTP_403_FORBIDDEN),
        ({"chat_id": "chat-foreign"}, status.HTTP_404_NOT_FOUND),
    ],
)
async def test_route_rejects_a_response_with_a_wrong_token_or_chat(
    monkeypatch: pytest.MonkeyPatch, wrong_field: dict[str, str], expected_status: int
) -> None:
    """A leaked or guessed turn id without the frame's own token and chat cannot answer the pause."""
    cache = _FakeCache()
    _seed_active_pause(cache, "org-1", "chat-1", "turn-1", "tok-1")
    monkeypatch.setattr(app._inst, "CACHE", cache, raising=False)
    organization = SimpleNamespace(organization_id="org-1")

    with pytest.raises(HTTPException) as excinfo:
        await ember_credential_response(_response_request(action="skip", **wrong_field), organization=organization)
    assert excinfo.value.status_code == expected_status
    assert credential_response_cache_key("org-1", "chat-1", "turn-1") not in cache.store


@pytest.mark.asyncio
async def test_route_rejects_bad_token_before_looking_up_credential_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """A bad token must not reach the credential-id DB lookup -- org auth alone
    can't authorize this turn, and doing the lookup first turns a wrong-token
    response into a small authenticated credential-id existence oracle."""
    cache = _FakeCache()
    _seed_active_pause(cache, "org-1", "chat-1", "turn-1", "tok-real")
    monkeypatch.setattr(app._inst, "CACHE", cache, raising=False)
    lookup = AsyncMock(return_value=[_make_credential(credential_id="cred_real")])
    monkeypatch.setattr(app, "DATABASE", SimpleNamespace(credentials=SimpleNamespace(get_credentials_by_ids=lookup)))
    organization = SimpleNamespace(organization_id="org-1")

    with pytest.raises(HTTPException) as excinfo:
        await ember_credential_response(
            _response_request(action="connected", credential_id="cred_real", resume_token="tok-wrong"),
            organization=organization,
        )
    assert excinfo.value.status_code == status.HTTP_403_FORBIDDEN
    lookup.assert_not_called()


@pytest.mark.asyncio
async def test_route_409_on_replay_after_first_accepted_response(monkeypatch: pytest.MonkeyPatch) -> None:
    """First accepted response consumes the pause; a replay of the same POST is rejected."""
    cache = _FakeCache()
    _seed_active_pause(cache, "org-1", "chat-1", "turn-1", "tok-1")
    monkeypatch.setattr(app._inst, "CACHE", cache, raising=False)
    organization = SimpleNamespace(organization_id="org-1")

    first = await ember_credential_response(_response_request(action="skip"), organization=organization)
    assert first.result == "accepted"

    with pytest.raises(HTTPException) as excinfo:
        await ember_credential_response(_response_request(action="skip"), organization=organization)
    assert excinfo.value.status_code == status.HTTP_409_CONFLICT


@pytest.mark.asyncio
async def test_route_410_when_response_arrives_after_the_frame_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    """The record's Redis TTL outlives the wait window for grace on a slow poll,
    but a response after the deadline the frame told the client about must still
    be rejected -- the waiter already gave up and the turn finalized without it."""
    cache = _FakeCache()
    _seed_active_pause(
        cache, "org-1", "chat-1", "turn-1", "tok-1", expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)
    )
    monkeypatch.setattr(app._inst, "CACHE", cache, raising=False)
    organization = SimpleNamespace(organization_id="org-1")

    with pytest.raises(HTTPException) as excinfo:
        await ember_credential_response(_response_request(action="skip"), organization=organization)
    assert excinfo.value.status_code == status.HTTP_410_GONE
    assert credential_response_cache_key("org-1", "chat-1", "turn-1") not in cache.store


@pytest.mark.asyncio
async def test_resolve_credential_pause_rejections_are_typed() -> None:
    """resolve_credential_pause raises CredentialPauseRejection (not HTTPException) so it stays route-agnostic."""
    cache = _FakeCache()

    with pytest.raises(CredentialPauseRejection) as excinfo:
        await resolve_credential_pause(
            cache,
            organization_id="org-1",
            workflow_copilot_chat_id="chat-1",
            turn_id="turn-1",
            resume_token="tok-1",
            action="skip",
            credential_id=None,
        )
    assert excinfo.value.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.asyncio
async def test_missing_credential_run_failure_pauses_the_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """Loop-level pin for the same fix, through the real finalize seam."""
    ctx = make_ember_context()
    ctx.organization_id = "org-1"
    ctx.turn_id = "turn-nudge-race"
    ctx.client_supports_credential_pause = True
    ctx.workflow_copilot_chat_id = "chat-1"
    ctx.last_test_ok = False
    ctx.test_after_update_done = True
    ctx.latest_diagnosis_repair_contract = _repair_contract(
        RepairNextAction.ASK, DiagnosisFailureType.MISSING_CREDENTIAL_OR_INIT
    )
    ctx.request_policy = RequestPolicy()

    cache = _FakeCache()
    cache.store[credential_response_cache_key("org-1", "chat-1", "turn-nudge-race")] = encode_credential_response(
        "skip", None, "tok-1"
    )
    monkeypatch.setattr(credential_pause_module.app._inst, "CACHE", cache, raising=False)
    monkeypatch.setattr(credential_pause_module, "CREDENTIAL_RESPONSE_POLL_SECONDS", 0.01)

    stream = _make_stream()
    fake_result = _fake_result()
    calls: list[dict[str, Any]] = []

    def fake_run_streamed(*args: Any, **kwargs: Any) -> Any:
        calls.append(kwargs)
        return fake_result

    async def fake_stream_to_sse(result: Any, s: Any, c: Any) -> None:
        return None

    monkeypatch.setattr("skyvern.forge.sdk.ember.enforcement.Runner.run_streamed", fake_run_streamed)
    monkeypatch.setattr("skyvern.forge.sdk.ember.streaming_adapter.stream_to_sse", fake_stream_to_sse)

    config = EmberConfig(credential_pause_enabled=True, credential_pause_timeout_seconds=5)

    returned = await run_with_enforcement(
        agent=MagicMock(),
        initial_input="hello",
        ctx=ctx,
        stream=stream,
        run_config=RunConfig(),
        ember_config=config,
    )

    assert returned is fake_result
    # If maybe_credential_pause didn't clear the stale last_test_ok=False on
    # skip, the resumed reply would be intercepted by the failed-test nudge
    # for a 3rd Runner call instead of finalizing here.
    assert len(calls) == 2
    frame_types = [call.args[0].type for call in stream.send.await_args_list]
    assert frame_types.count(EmberStreamMessageType.CREDENTIAL_REQUIRED) == 1


# ---------------------------------------------------------------------------
# _copilot_seconds_remaining must credit pause time, or a long pause late in
# the turn FORBIDS the very test the connected credential was for
# (blockers.py's _late_block_running_call_signal).
# ---------------------------------------------------------------------------


def test_ember_seconds_remaining_credits_pause_time() -> None:
    ctx = SimpleNamespace(ember_run_start_monotonic=time.monotonic() - 1000.0, ember_credential_pause_seconds=300.0)

    remaining = _ember_seconds_remaining(ctx)

    # Uncredited, the budget would be spent against 1000s rather than the 700s of counted work.
    assert remaining is not None
    assert remaining == pytest.approx(TOTAL_TIMEOUT_SECONDS - 700.0, abs=1.0)


# ---------------------------------------------------------------------------
# A client that can't render credential_required must never be paused for,
# or it stares at "Working..." until the timeout.
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("client_supports", [False, True])
def test_transport_ready_follows_client_support(client_supports: bool) -> None:
    ctx = make_ember_context()
    ctx.client_supports_credential_pause = client_supports
    ctx.latest_diagnosis_repair_contract = make_missing_credential_ask_contract()
    ctx.request_policy = RequestPolicy()
    config = EmberConfig(credential_pause_enabled=True)

    assert credential_pause_module.credential_pause_transport_ready(ctx, config) is client_supports


@pytest.mark.asyncio
async def test_unsupported_client_never_pauses_even_with_everything_else_true(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails on old code: no client-support guard existed, so a pre-12139 FE
    build (or the env flag on with an unwired client) got paused and the FE
    silently dropped the unknown frame -- a guaranteed ~timeout-length hang."""
    ctx = make_ember_context()
    ctx.latest_diagnosis_repair_contract = make_missing_credential_ask_contract()
    ctx.request_policy = RequestPolicy()
    # ctx.client_supports_credential_pause left at its False default.

    cache = _FakeCache()
    monkeypatch.setattr(credential_pause_module.app._inst, "CACHE", cache, raising=False)
    stream = _make_stream()
    config = EmberConfig(credential_pause_enabled=True, credential_pause_timeout_seconds=5)

    resume_msgs = await maybe_credential_pause(ctx, _fake_result(), stream, config)

    assert resume_msgs is None
    stream.send.assert_not_awaited()


# ---------------------------------------------------------------------------
# The poller must resolve before checking disconnect, or an already-arrived
# response (connect-then-refresh) is discarded as a timeout instead of being
# read.
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_poller_resolves_before_checking_disconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails on old code: is_disconnected() was checked first in the poll loop,
    so a response that arrives during the sleep window is discarded as a
    timeout once the client has since disconnected."""
    ctx = make_ember_context()
    ctx.organization_id = "org-1"
    ctx.turn_id = "turn-race"
    ctx.workflow_copilot_chat_id = "chat-1"
    ctx.client_supports_credential_pause = True
    ctx.latest_diagnosis_repair_contract = make_missing_credential_ask_contract()
    ctx.request_policy = RequestPolicy()

    cache = _FakeCache()
    monkeypatch.setattr(credential_pause_module.app._inst, "CACHE", cache, raising=False)
    monkeypatch.setattr(credential_pause_module, "CREDENTIAL_RESPONSE_POLL_SECONDS", 0.1)

    async def _populate_during_sleep() -> None:
        await asyncio.sleep(0.02)
        cache.store[credential_response_cache_key("org-1", "chat-1", "turn-race")] = encode_credential_response(
            "skip", None, "tok-1"
        )

    stream = MagicMock()
    stream.send = AsyncMock(return_value=True)
    # Connected for the top-level guard and the post-send re-check; "gone" for
    # every poll-loop check after.
    stream.is_disconnected = AsyncMock(side_effect=[False, False] + [True] * 10)
    config = EmberConfig(credential_pause_enabled=True, credential_pause_timeout_seconds=5)

    populate_task = asyncio.ensure_future(_populate_during_sleep())
    try:
        resume_msgs = await maybe_credential_pause(ctx, _fake_result(), stream, config)
    finally:
        await populate_task

    assert resume_msgs is not None
    assert ctx.credential_pause_outcome == "skipped"


# ---------------------------------------------------------------------------
# The pause must gate on a SHARED cache, not merely a non-None one -- a
# same-process-only cache (LocalCache) guarantees a hang in a multi-worker
# deployment since the poller and the POST can land on different workers.
# ---------------------------------------------------------------------------


def test_local_cache_is_not_shared() -> None:
    from skyvern.forge.sdk.cache.local import LocalCache

    assert LocalCache().is_shared is False


@pytest.mark.asyncio
async def test_non_shared_cache_never_pauses(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails on old code: `cache is None` was the only cache guard, so a
    same-process-only cache (LocalCache in a multi-worker OSS deployment)
    passed it and produced a guaranteed hang."""
    ctx = make_ember_context()
    ctx.client_supports_credential_pause = True
    ctx.latest_diagnosis_repair_contract = make_missing_credential_ask_contract()
    ctx.request_policy = RequestPolicy()

    cache = _FakeCache()
    cache.is_shared = False
    monkeypatch.setattr(credential_pause_module.app._inst, "CACHE", cache, raising=False)
    stream = _make_stream()
    config = EmberConfig(credential_pause_enabled=True, credential_pause_timeout_seconds=5)

    resume_msgs = await maybe_credential_pause(ctx, _fake_result(), stream, config)

    assert resume_msgs is None
    stream.send.assert_not_awaited()


# ---------------------------------------------------------------------------
# CredentialPauseResolution sanity
# ---------------------------------------------------------------------------


def test_credential_pause_resolution_defaults_credential_to_none() -> None:
    resolution = CredentialPauseResolution(action="skip")
    assert resolution.credential is None


def _ask_origin_policy(*ask_login_page_urls: str) -> RequestPolicy:
    return RequestPolicy(credential_ask_login_page_urls=list(ask_login_page_urls))


def _named_site_policy(site_url: str = "https://portal.example.com/login") -> RequestPolicy:
    return RequestPolicy(user_provided_site_urls=[site_url])


def _tool_ctx(
    monkeypatch: pytest.MonkeyPatch, cache: _FakeCache | None = None, poll_seconds: float | None = 0.01
) -> EmberContext:
    ctx = make_ember_context()
    ctx.organization_id = "org-1"
    ctx.turn_id = "turn-1"
    ctx.workflow_copilot_chat_id = "chat-1"
    ctx.client_supports_credential_pause = True
    ctx.ember_config = EmberConfig(credential_pause_enabled=True, credential_pause_timeout_seconds=5)
    ctx.request_policy = _named_site_policy()
    ctx.stream = _make_stream()
    monkeypatch.setattr(credential_pause_module.app._inst, "CACHE", cache or _FakeCache(), raising=False)
    if poll_seconds is not None:
        monkeypatch.setattr(credential_pause_module, "CREDENTIAL_RESPONSE_POLL_SECONDS", poll_seconds)
    return ctx


async def _ask(
    ctx: EmberContext, login_page_url: str = "https://portal.example.com/login", *, generate: bool = False
) -> dict[str, Any]:
    registration = CredentialRegistration(**_REGISTRATION) if generate else None
    return await _request_credential(login_page_url, "This site needs a sign-in.", ctx, registration=registration)


@pytest.mark.parametrize(
    ("ask_urls", "stamped"),
    [
        (["https://portal.example.com/login"], {"cred_1": "https://portal.example.com/login"}),
        (["https://portal.example.com/login", "https://other.example.com/login"], {}),
    ],
)
def test_connected_resume_stamps_an_origin_only_when_the_ask_names_one(
    ask_urls: list[str], stamped: dict[str, str]
) -> None:
    policy = _ask_origin_policy(*ask_urls)

    credential_pause_module.apply_connected_credential_to_policy(make_ember_context(), policy, _make_credential())

    assert policy.live_page_admitted_urls == stamped


@pytest.mark.asyncio
async def test_generated_credential_connected_from_a_multi_origin_ask_gets_no_fill_grant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _tool_ctx(monkeypatch)
    ctx.request_policy = _ask_origin_policy("https://portal.example.com/login", "https://other.example.com/login")
    ctx.block_authoring_policy = BlockAuthoringPolicy.CODE_ONLY_BROWSER
    ctx.org_credentials_for_turn = []

    credential_pause_module.apply_connected_credential_to_policy(ctx, ctx.request_policy, _make_credential("cred_new"))
    grant, error = await tools_module.credential_fill._credential_fill_origin_grant(ctx, "cred_new")

    assert ctx.request_policy.live_page_admitted_urls == {}
    assert grant is None and error


def test_connected_resume_names_the_picked_credential_superseding_an_earlier_mention() -> None:
    """The fill seam's which-credential check is set equality, so a card answer must replace an
    earlier prose mention, not join it."""
    policy = _ask_origin_policy("https://portal.example.com/login")
    policy.current_turn_named_credential_ids = {"cred_earlier"}

    credential_pause_module.apply_connected_credential_to_policy(make_ember_context(), policy, _make_credential())

    assert policy.current_turn_named_credential_ids == {"cred_1"}


def test_connected_resume_does_not_duplicate_an_already_resolved_credential() -> None:
    policy = _ask_origin_policy("https://portal.example.com/login")
    credential = _make_credential()
    policy.resolved_credentials = [credential]

    credential_pause_module.apply_connected_credential_to_policy(make_ember_context(), policy, credential)

    assert [resolved.credential_id for resolved in policy.resolved_credentials] == ["cred_1"]


@pytest.mark.parametrize(
    "login_urls",
    [[], ["https://portal.example.com/login"], ["https://portal.example.com/login", "https://other.example.com/login"]],
)
def test_a_card_connected_credential_keeps_its_durable_cross_turn_approval(login_urls: list[str]) -> None:
    ctx = make_ember_context()
    policy = _ask_origin_policy(*login_urls)
    ctx.request_policy = policy

    credential_pause_module.apply_connected_credential_to_policy(ctx, policy, _make_credential())
    carried = record_approved_credentials_in_global_llm_context(ctx, None)

    assert [record.credential_id for record in StructuredContext.from_json_str(carried).approved_credentials] == [
        "cred_1"
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("previous_origin", [None, "", "https://old.example.net/login"])
@pytest.mark.parametrize(
    "login_url",
    [
        "https://portal.example.com/login",
        "https://portal.example.com/login?code=synthetic-code&state=synthetic-state#synthetic-token",
    ],
)
async def test_card_selection_keeps_its_origin_on_the_next_turn(
    monkeypatch: pytest.MonkeyPatch, previous_origin: str | None, login_url: str
) -> None:
    ctx = make_ember_context()
    ctx.request_policy = _ask_origin_policy(login_url)
    ctx.request_policy.persisted_workflow_credential_ids = {"cred_1"}
    previous = StructuredContext()
    if previous_origin is not None:
        previous.approved_credentials = [ApprovedCredential(credential_id="cred_1", admitted_url=previous_origin)]
    credential_pause_module.apply_connected_credential_to_policy(ctx, ctx.request_policy, _make_credential())
    carried = record_approved_credentials_in_global_llm_context(ctx, previous.to_json_str())
    assert carried is not None
    records = StructuredContext.from_json_str(carried).approved_credentials
    assert records == [ApprovedCredential(credential_id="cred_1", admitted_url="https://portal.example.com/login")]

    next_policy = RequestPolicy()
    _stub_credential_lookup(monkeypatch, _make_credential())
    await _seed_prior_approved_credentials(next_policy, organization_id="org-1", global_llm_context=carried)
    next_ctx = make_ember_context()
    next_ctx.request_policy = next_policy
    next_ctx.block_authoring_policy = BlockAuthoringPolicy.CODE_ONLY_BROWSER
    grant, error = await tools_module.credential_fill._credential_fill_origin_grant(next_ctx, "cred_1")
    assert error is None
    assert grant is not None
    assert tools_module.credential_fill._within_grant("https://portal.example.com/password", grant)
    assert not tools_module.credential_fill._within_grant("https://sso.example.com/login", grant)
    assert not tools_module.credential_fill._within_grant("https://elsewhere.example.net/login", grant)
    assert not tools_module.credential_fill._within_grant("https://old.example.net/login", grant)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "login_url",
    [
        r"https://trusted.example\@evil.example/login",
        "https://synthetic-user:synthetic-password@portal.example.com/login",
        "https://portal.example.com:invalid/login",
    ],
)
async def test_invalid_card_origin_cannot_create_cross_turn_approval(
    monkeypatch: pytest.MonkeyPatch, login_url: str
) -> None:
    ctx = _tool_ctx(monkeypatch, _answered_cache("connected", "cred_1"))
    _stub_credential_lookup(monkeypatch, _make_credential())
    result = await _ask(ctx, login_url)
    assert result["ok"] is False
    assert ctx.credential_pause_connected_credential_id is None

    # Retained state must also fail closed if it predates validation at the card boundary.
    ctx.request_policy = _ask_origin_policy(login_url)
    credential_pause_module.apply_connected_credential_to_policy(ctx, ctx.request_policy, _make_credential())
    carried = record_approved_credentials_in_global_llm_context(ctx, None)
    assert StructuredContext.from_json_str(carried).approved_credentials == []


@pytest.mark.asyncio
@pytest.mark.parametrize("user_named", [False, True])
async def test_saved_workflow_resolution_requires_user_selection_for_chat_approval(
    monkeypatch: pytest.MonkeyPatch, user_named: bool
) -> None:
    ctx = make_ember_context()
    ctx.request_policy = RequestPolicy(
        resolved_credentials=[_make_credential()],
        persisted_workflow_credential_ids={"cred_1"},
        current_turn_named_credential_ids={"cred_1"} if user_named else set(),
    )
    carried = record_approved_credentials_in_global_llm_context(ctx, None)
    next_policy = RequestPolicy()
    _stub_credential_lookup(monkeypatch, _make_credential())
    await _seed_prior_approved_credentials(next_policy, organization_id="org-1", global_llm_context=carried)
    assert [credential.credential_id for credential in next_policy.resolved_credentials] == (
        ["cred_1"] if user_named else []
    )


@pytest.mark.asyncio
async def test_card_approval_preserves_explicit_port_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = make_ember_context()
    ctx.request_policy = _ask_origin_policy("https://portal.example.com:0/login?code=synthetic-code")
    credential_pause_module.apply_connected_credential_to_policy(ctx, ctx.request_policy, _make_credential())
    carried = record_approved_credentials_in_global_llm_context(ctx, None)
    next_policy = RequestPolicy()
    _stub_credential_lookup(monkeypatch, _make_credential())
    await _seed_prior_approved_credentials(next_policy, organization_id="org-1", global_llm_context=carried)
    next_ctx = make_ember_context()
    next_ctx.request_policy = next_policy
    next_ctx.block_authoring_policy = BlockAuthoringPolicy.CODE_ONLY_BROWSER
    grant, error = await tools_module.credential_fill._credential_fill_origin_grant(next_ctx, "cred_1")
    assert error is None
    assert grant is not None
    assert tools_module.credential_fill._within_grant("https://portal.example.com:0/password", grant)
    assert not tools_module.credential_fill._within_grant("https://portal.example.com/password", grant)


@pytest.mark.parametrize("already_approved", [False, True])
def test_page_only_admission_does_not_become_durable_approval(already_approved: bool) -> None:
    ctx = make_ember_context()
    ctx.request_policy = RequestPolicy(
        resolved_credentials=[_make_credential()],
        live_page_admitted_urls={"cred_1": "https://portal.example.com/login"},
    )
    previous = StructuredContext()
    if already_approved:
        previous.approved_credentials = [
            ApprovedCredential(credential_id="cred_1", admitted_url="https://old.example.com/login")
        ]
    carried = record_approved_credentials_in_global_llm_context(ctx, previous.to_json_str())
    assert StructuredContext.from_json_str(carried).approved_credentials == previous.approved_credentials


def _answered_cache(action: str, credential_id: str | None = None) -> _FakeCache:
    cache = _FakeCache()
    cache.store[credential_response_cache_key("org-1", "chat-1", "turn-1")] = encode_credential_response(
        action, credential_id, "tok-1"
    )
    return cache


def _stub_credential_lookup(
    monkeypatch: pytest.MonkeyPatch, credential: Credential, vault_row: AsyncMock | None = None
) -> None:
    monkeypatch.setattr(
        credential_pause_module.app,
        "DATABASE",
        SimpleNamespace(
            credentials=SimpleNamespace(
                get_credentials_by_ids=AsyncMock(return_value=[credential]),
                get_credential=vault_row or AsyncMock(return_value=None),
            ),
            debug=SimpleNamespace(mark_debug_session_user_controlled=AsyncMock(return_value=None)),
        ),
    )


@pytest.mark.asyncio
async def test_the_tool_call_raises_the_card_and_returns_the_connected_credential_to_the_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails without the tool: nothing pre-run raises the card, so the turn finalizes with a prose
    ask and no frame. Fails again if the answer is not returned as this call's own typed result."""
    ctx = _tool_ctx(monkeypatch, _answered_cache("connected", "cred_1"))
    _stub_credential_lookup(monkeypatch, _make_credential())

    result = await _ask(ctx)

    assert result["status"] == "connected"
    assert result["credential_id"] == "cred_1"
    frame = ctx.stream.send.await_args_list[0].args[0]
    assert frame.type is EmberStreamMessageType.CREDENTIAL_REQUIRED
    assert frame.reason == "login_credentials_unresolved"
    assert frame.login_page_urls == ["https://portal.example.com/login"]
    assert frame.message == "This site needs a sign-in."
    assert ctx.request_policy.live_page_admitted_urls == {"cred_1": "https://portal.example.com/login"}
    assert ctx.request_policy.current_turn_named_credential_ids == {"cred_1"}
    assert ctx.request_policy.allow_run_blocks is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first_answer", "first_status"),
    [(("signed_in", None), "signed_in"), (("connected", "cred_1"), "connected"), (("skip", None), "skipped")],
    ids=["signed_in", "connected", "skipped"],
)
async def test_a_settled_card_leaves_the_models_next_ask_free_to_open_a_fresh_card(
    monkeypatch: pytest.MonkeyPatch, first_answer: _CardAnswer, first_status: str
) -> None:
    """A Done can save a browser state whose next test is still signed out, so the model's next ask must
    reach the user as a new card rather than an already_asked from the settled one."""
    cache = _FakeCache()
    ctx = _tool_ctx(monkeypatch, cache)
    _stub_credential_lookup(monkeypatch, _make_credential())
    ctx.stream.send = AsyncMock(side_effect=_answer_each_card(cache, [first_answer, ("connected", "cred_1")]))

    first = await _call_ask_tool(ctx)
    ctx.last_test_ok = False
    second = await _call_ask_tool(ctx)

    assert first["status"] == first_status
    assert (second["status"], second.get("credential_id")) == ("connected", "cred_1")
    assert [card.resume_token for card in _sent_cards(ctx)] == ["tok-1", "tok-2"]
    assert [(resolved.resume_token, resolved.outcome) for resolved in _sent_resolutions(ctx)] == [
        ("tok-1", first_status),
        ("tok-2", "connected"),
    ]
    assert ctx.credential_pause_outcome == "connected"


@pytest.mark.usefixtures("card_clock")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("first_card", "credited"), [("unanswered", False), ("start_sign_in", True)], ids=["nobody_there", "signing_in"]
)
async def test_an_unanswered_card_returns_past_the_deadline_and_counts_against_the_turn_unless_someone_signed_in(
    monkeypatch: pytest.MonkeyPatch, first_card: Literal["unanswered", "start_sign_in"], credited: bool
) -> None:
    cache = _FakeCache()
    ctx = _tool_ctx(monkeypatch, cache)
    ctx.ember_config = EmberConfig(credential_pause_enabled=True, credential_pause_timeout_seconds=1)
    ctx.browser_session_id = "pbs_debug"
    monkeypatch.setattr(settings, "EMBER_MANUAL_SIGN_IN_TIMEOUT_SECONDS", 1)
    _stub_credential_lookup(monkeypatch, _make_credential())
    ctx.stream.send = AsyncMock(side_effect=_answer_each_card(cache, [(first_card, None), ("connected", "cred_1")]))

    # Far past the fake-clock card, so it only fires on a real hang, and short of the grace a spent wait reschedules it
    # to (so the pause still takes the one-shot grace path). The test reads the backstop itself: it must be suspended
    # while the card waits and pushed out to the grace once the wait ends.
    suspended_while_waiting: list[float | None] = []
    card_clock_sleep = credential_pause_module.asyncio.sleep

    async def watch_the_backstop(seconds: float) -> None:
        suspended_while_waiting.append(deadline.when())
        await card_clock_sleep(seconds)

    monkeypatch.setattr(credential_pause_module, "asyncio", ScopedAsyncio(sleep=watch_the_backstop))
    async with asyncio.timeout(10) as deadline:
        original_backstop = deadline.when()
        assert original_backstop is not None
        ctx.model_stream_deadline = deadline
        first = await _call_ask_tool(ctx)
        credited_after_first = ctx.ember_credential_pause_seconds
        backstop_after_first = deadline.when()
        second = await _call_ask_tool(ctx)

    assert (first["status"], first["outcome"]) == ("unanswered", "timeout")
    assert suspended_while_waiting and set(suspended_while_waiting) == {None}
    assert backstop_after_first is not None
    assert backstop_after_first >= original_backstop + (CHARGED_WAIT_BACKSTOP_GRACE_SECONDS - 10)
    # The backstop's grace is one-shot: a later card in a spent turn no longer pushes it out.
    assert deadline.when() == backstop_after_first
    assert (credited_after_first > 0.0) is credited
    assert (second["status"], second.get("credential_id")) == ("connected", "cred_1")
    assert [card.resume_token for card in _sent_cards(ctx)] == ["tok-1", "tok-2"]


def test_overlapping_waits_credit_only_the_time_someone_was_answering() -> None:
    def waiting_ctx() -> SimpleNamespace:
        return SimpleNamespace(
            human_input_wait=HumanInputWait(),
            model_stream_deadline=None,
            ember_question_pause_seconds=0.0,
            ember_credential_pause_seconds=0.0,
        )

    question_outlasts_card = waiting_ctx()
    with pause_human_input(question_outlasts_card, "question"):  # type: ignore[arg-type]
        with pause_human_input(question_outlasts_card, "credential") as card:  # type: ignore[arg-type]
            card.unattended = True
        time.sleep(0.01)

    card_outlasts_question = waiting_ctx()
    with pause_human_input(card_outlasts_question, "credential") as card:  # type: ignore[arg-type]
        with pause_human_input(card_outlasts_question, "question"):  # type: ignore[arg-type]
            pass
        time.sleep(0.2)
        card.unattended = True

    assert question_outlasts_card.ember_question_pause_seconds > 0.0
    assert card_outlasts_question.ember_credential_pause_seconds < 0.1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "answered"),
    [
        ({}, "connected"),
        ({"credential_id": "cred_1", "code_field_selector": "#otp"}, "saved_without_authenticator"),
    ],
    ids=["pick", "one_time_code"],
)
async def test_an_ask_issued_while_a_card_is_open_opens_no_second_card(
    monkeypatch: pytest.MonkeyPatch, arguments: dict[str, str], answered: str
) -> None:
    response_key = credential_response_cache_key("org-1", "chat-1", "turn-1")
    ctx = _tool_ctx(monkeypatch, _SlowAnswerCache(response_key, 0.2, "connected"))
    if arguments:
        wire_credential_vault(monkeypatch, PasswordCredential(username="u", password="p", totp=None))
    else:
        _stub_credential_lookup(monkeypatch, _make_credential())

    async def slow_binding(*_args: object) -> str:
        await asyncio.sleep(0.05)
        return "no code field"

    monkeypatch.setattr(credential_fill_module, "_bind_one_time_code_challenge", slow_binding)

    results = await asyncio.gather(_call_ask_tool(ctx, **arguments), _call_ask_tool(ctx, **arguments))
    refused = next((result for result in results if result["status"] == "already_asked"), {})

    assert sorted(result["status"] for result in results) == ["already_asked", answered]
    assert "outcome" not in refused
    assert [card.resume_token for card in _sent_cards(ctx)] == ["tok-1"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answers", "settled_outcome"),
    [
        ([("signed_in", None)], "signed_in"),
        ([("skip", None)], "skipped"),
        ([("connected", "cred_1"), ("skip", None)], "skipped"),
    ],
    ids=["signed_in", "skipped", "connected_then_skipped"],
)
async def test_a_run_derived_ask_does_not_reopen_a_card_the_model_raised(
    monkeypatch: pytest.MonkeyPatch, answers: list[_CardAnswer], settled_outcome: str
) -> None:
    cache = _FakeCache()
    ctx = _tool_ctx(monkeypatch, cache)
    _stub_credential_lookup(monkeypatch, _make_credential())
    ctx.stream.send = AsyncMock(side_effect=_answer_each_card(cache, answers))
    for _ in answers:
        await _call_ask_tool(ctx)
    ctx.latest_diagnosis_repair_contract = make_missing_credential_ask_contract()
    ctx.request_policy.login_page_urls = ["https://portal.example.com/login"]
    stream = _make_stream()

    assert credential_pause_module.credential_pause_reason(ctx) == "missing_credential_run_failure"
    assert await maybe_credential_pause(ctx, _fake_result(), stream, ctx.ember_config) is None
    stream.send.assert_not_awaited()
    assert ctx.credential_pause_outcome == settled_outcome


@pytest.mark.asyncio
async def test_two_cards_answered_with_different_logins_both_become_durable_approvals(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx, statuses = await _answer_two_cards_with_different_logins(monkeypatch)
    carried = StructuredContext.from_json_str(record_approved_credentials_in_global_llm_context(ctx, None))

    assert statuses == ["connected", "connected"]
    assert {approval.credential_id: approval.admitted_url for approval in carried.approved_credentials} == {
        "cred_a": "https://portal.example.com/login",
        "cred_b": "https://portal.example.com/login",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("server_bound_before_the_card", [False, True])
async def test_an_earlier_card_pick_survives_a_later_card_while_fill_targets_the_later_one(
    monkeypatch: pytest.MonkeyPatch, server_bound_before_the_card: bool
) -> None:
    ctx, _ = await _answer_two_cards_with_different_logins(monkeypatch, server_bound_a=server_bound_before_the_card)
    ctx.request_policy.canonical_user_message = "use cred_missing"
    ctx.block_authoring_policy = BlockAuthoringPolicy.CODE_ONLY_BROWSER

    earlier_pick = await tools_module.credentials._resolve_exact_credential("cred_a", ctx)
    missing = await tools_module.credentials._resolve_exact_credential("cred_missing", ctx)
    grant, error = await tools_module.credential_fill._credential_fill_origin_grant(ctx, "cred_b")

    assert earlier_pick["ok"] is True
    assert missing["ok"] is False
    assert "cred_a" in {credential.credential_id for credential in ctx.request_policy.resolved_credentials}
    assert ctx.request_policy.current_turn_named_credential_ids == {"cred_a", "cred_b"}
    assert error is None and grant is not None


async def _answer_two_cards_with_different_logins(
    monkeypatch: pytest.MonkeyPatch, *, server_bound_a: bool = False
) -> tuple[EmberContext, list[str]]:
    cache = _FakeCache()
    ctx = _tool_ctx(monkeypatch, cache)
    logins = [_make_credential("cred_a", "Login A"), _make_credential("cred_b", "Login B")]
    if server_bound_a:
        ctx.request_policy.resolved_credentials = [logins[0]]
        ctx.request_policy.auto_bound_credentials = [logins[0]]
    monkeypatch.setattr(tools_module.credentials, "load_credentials", AsyncMock(return_value=logins))
    monkeypatch.setattr(
        credential_pause_module.app,
        "DATABASE",
        SimpleNamespace(
            credentials=SimpleNamespace(
                get_credentials_by_ids=AsyncMock(
                    side_effect=lambda ids, **_: [login for login in logins if login.credential_id in ids]
                ),
                get_credential=AsyncMock(return_value=None),
            ),
            organizations=SimpleNamespace(get_valid_org_auth_token=AsyncMock(return_value=None)),
        ),
    )
    ctx.stream.send = AsyncMock(
        side_effect=_answer_each_card(cache, [("connected", "cred_a"), ("connected", "cred_b")])
    )

    return ctx, [(await _call_ask_tool(ctx))["status"] for _ in logins]


@pytest.mark.asyncio
async def test_each_settled_card_keeps_its_own_turn_end_receipt(monkeypatch: pytest.MonkeyPatch) -> None:
    cache = _FakeCache()
    ctx = _tool_ctx(monkeypatch, cache)
    _stub_credential_lookup(monkeypatch, _make_credential())
    ctx.stream.send = AsyncMock(side_effect=_answer_each_card(cache, [("connected", "cred_1"), ("skip", None)]))
    await _call_ask_tool(ctx)
    await _call_ask_tool(ctx)

    result = _make_agent_result(
        ctx,
        user_response="ok",
        updated_workflow=None,
        turn_outcome=TurnOutcome(response_kind=ResponseKind.BUILD),
        narrative_payload=_backfill_payload(),
    )

    assert result.narrative_payload is not None
    assert result.narrative_payload["credentialPause"] == {"outcome": "skipped"}
    assert result.narrative_payload["credentialPauses"] == [
        {"outcome": "connected", "credentialId": "cred_1"},
        {"outcome": "skipped"},
    ]


@pytest.mark.asyncio
async def test_a_second_card_cancelled_mid_wait_keeps_the_first_cards_turn_end_receipt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = _FakeCache()
    ctx = _tool_ctx(monkeypatch, cache)
    _stub_credential_lookup(monkeypatch, _make_credential())
    answer_first = _answer_each_card(cache, [("connected", "cred_1")])
    second_card_open = asyncio.Event()

    async def send(
        frame: EmberCredentialRequiredUpdate | EmberCredentialPauseResolvedUpdate,
    ) -> bool:
        if frame.type == EmberStreamMessageType.CREDENTIAL_REQUIRED and frame.resume_token == "tok-2":
            second_card_open.set()
            return True
        return await answer_first(frame)

    ctx.stream.send = AsyncMock(side_effect=send)
    assert (await _call_ask_tool(ctx))["status"] == "connected"
    second = asyncio.create_task(_call_ask_tool(ctx))
    await asyncio.wait_for(second_card_open.wait(), 1)
    second.cancel()
    with pytest.raises(asyncio.CancelledError):
        await second

    result = _make_agent_result(
        ctx,
        user_response="ok",
        updated_workflow=None,
        turn_outcome=TurnOutcome(response_kind=ResponseKind.BUILD),
        narrative_payload=_backfill_payload(),
    )

    assert result.narrative_payload is not None
    assert result.narrative_payload["credentialPause"] == {"outcome": "connected", "credentialId": "cred_1"}


@pytest.mark.asyncio
async def test_an_unanswered_card_returns_a_typed_outcome_rather_than_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The user can walk away from an open card; the model must get a typed arm it can act on
    instead of a failed call it would retry or narrate as a breakage."""
    ctx = _tool_ctx(monkeypatch)
    ctx.ember_config = EmberConfig(credential_pause_enabled=True, credential_pause_timeout_seconds=0)

    result = await _ask(ctx)

    assert result["ok"] is True
    assert result["status"] == "unanswered"
    assert result["outcome"] == "timeout"
    assert result["next"]
    ctx.stream.send.assert_awaited()


@pytest.mark.asyncio
async def test_the_tool_offers_a_discovered_site_and_binds_only_the_users_card_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _tool_ctx(monkeypatch, _answered_cache("connected", "cred_1"))
    _stub_credential_lookup(monkeypatch, _make_credential())
    ctx.request_policy.discovered_credentials.append(_make_credential("cred_most_bound", "Most bound login"))
    agent = {"workflow_permanent_id": "wpid_bound", "title": "Bound agent"}
    ctx.agents_by_credential_id_for_turn = {"cred_most_bound": [agent, agent, agent], "cred_unlisted": [agent]}

    result = await _request_credential(
        "https://elsewhere.example.net/login",
        "This site needs a sign-in.",
        ctx,
        suggested_credential_id="cred_most_bound",
    )

    assert result["status"] == "connected"
    frame = ctx.stream.send.await_args_list[0].args[0]
    assert frame.login_page_urls == ["https://elsewhere.example.net/login"]
    assert frame.credential_refs == ["cred_most_bound"]
    assert frame.suggested_credential_usage == {"cred_most_bound": 3}
    assert ctx.request_policy.live_page_admitted_urls == {"cred_1": "https://elsewhere.example.net/login"}
    assert ctx.request_policy.current_turn_named_credential_ids == {"cred_1"}
    assert [credential.credential_id for credential in ctx.request_policy.resolved_credentials] == ["cred_1"]


@pytest.mark.asyncio
@pytest.mark.parametrize("login_url", ["", "javascript:alert(1)", "not-a-url"])
async def test_the_card_requires_a_real_sign_in_url(monkeypatch: pytest.MonkeyPatch, login_url: str) -> None:
    ctx = _tool_ctx(monkeypatch)
    result = await _ask(ctx, login_url)
    assert result["ok"] is False
    ctx.stream.send.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("ask", ["ordinary", "generate_on_a_redacted_turn", "generate_unsupported_by_client"])
async def test_the_tool_reports_unavailable_with_a_prose_fallback_when_the_card_cannot_render(
    monkeypatch: pytest.MonkeyPatch, ask: str
) -> None:
    ctx = _tool_ctx(monkeypatch)
    ctx.client_supports_credential_pause = False
    if ask == "generate_on_a_redacted_turn":
        ctx.client_supports_credential_generation = True
        ctx.request_policy = _redacted_secret_policy("https://portal.example.com/login")

    result = await _ask(ctx, generate=ask != "ordinary")

    assert result["status"] == "unavailable"
    assert "registration" not in result["detail"]
    assert "Credentials page" in result["fallback"]
    assert ctx.request_policy.credential_ask_login_page_urls == []
    ctx.stream.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_tool_reports_unavailable_rather_than_raising_when_no_cache_is_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A deployment with no cache at all must degrade, not fault the turn on an attribute of None."""
    ctx = _tool_ctx(monkeypatch)
    monkeypatch.setattr(app._inst, "CACHE", None, raising=False)

    result = await _ask(ctx)

    assert result["status"] == "unavailable"
    ctx.stream.send.assert_not_awaited()


class _SlowAnswerCache(_FakeCache):
    """Answers the card only after ``delay_seconds``, standing in for a user who takes a moment."""

    def __init__(self, response_key: str, delay_seconds: float, action: str = "skip") -> None:
        super().__init__()
        self._response_key = response_key
        self._action = action
        self._ready_at = time.monotonic() + delay_seconds

    async def get(self, key: str) -> Any:
        if key == self._response_key and time.monotonic() >= self._ready_at:
            return encode_credential_response(self._action, "cred_1" if self._action == "connected" else None, "tok-1")
        return await super().get(key)


@pytest.mark.asyncio
async def test_cancelling_the_turn_while_the_card_is_open_stays_a_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The suspended deadline is handed back on the way out; a failure to reschedule it must not
    replace the cancellation with a RuntimeError the enforcement loop does not handle."""
    ctx = _tool_ctx(
        monkeypatch,
        _SlowAnswerCache(credential_response_cache_key("org-1", "chat-1", "turn-1"), 30),
    )

    async def ask_under_deadline() -> None:
        async with asyncio.timeout(30) as deadline:
            ctx.model_stream_deadline = deadline
            await _ask(ctx)

    task = asyncio.create_task(ask_under_deadline())
    await asyncio.sleep(0.05)
    task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert ctx.ember_credential_pause_seconds > 0


_RUN_TOOLS_GATED_ON_AN_OPEN_ASK = [
    ("run_blocks_and_collect_debug", {"block_labels": ["login"], "parameters": {}}),
    (
        "edit_block_and_run",
        {
            "label": "login",
            "expected_code": "old",
            "replacement_code": "new",
            "block_labels": ["login"],
            "parameters": {},
        },
    ),
    ("update_and_run_blocks", {"workflow": {"title": "draft"}, "block_labels": ["login"], "parameters": {}}),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool_name", "arguments"), _RUN_TOOLS_GATED_ON_AN_OPEN_ASK)
async def test_a_run_tool_called_alongside_the_ask_waits_for_the_user_to_answer(
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    arguments: dict[str, Any],
) -> None:
    """The provider issues sibling tool calls in one model response, so without this wait the run
    starts against the pre-card policy and the user answers a login the run already went without."""
    ctx = _tool_ctx(
        monkeypatch,
        _SlowAnswerCache(credential_response_cache_key("org-1", "chat-1", "turn-1"), 0.25, "connected"),
    )
    _stub_credential_lookup(monkeypatch, _make_credential())
    ctx.turn_origin = TurnOrigin.code_block_ai_fallback
    tool = {
        "run_blocks_and_collect_debug": tools_module.run_blocks_tool,
        "edit_block_and_run": tools_module.edit_block_and_run_tool,
        "update_and_run_blocks": tools_module.update_and_run_blocks_tool,
    }[tool_name]
    finished: list[str] = []

    async def ask() -> None:
        await _ask(ctx)
        finished.append("ask")

    async def run() -> None:
        await tool.on_invoke_tool(SimpleNamespace(context=ctx, tool_name=tool_name), json.dumps(arguments))
        finished.append("run")

    await asyncio.gather(ask(), run())

    assert finished == ["ask", "run"]
    assert ctx.credential_pause_outcome == "connected"


@pytest.mark.asyncio
async def test_an_ask_issued_alongside_a_run_renders_after_its_own_row(monkeypatch: pytest.MonkeyPatch) -> None:
    """Sibling calls in one model response log their rows before any of them runs, so the newest row
    when the ask starts is a sibling's rather than the ask's own."""
    ctx = _tool_ctx(
        monkeypatch,
        _SlowAnswerCache(credential_response_cache_key("org-1", "chat-1", "turn-1"), 0.01, "connected"),
    )
    _stub_credential_lookup(monkeypatch, _make_credential())
    ctx.narrator_state = NarratorState()
    for tool_name, call_id in (("request_credential", "call-ask"), ("run_blocks_and_collect_debug", "call-run")):
        ctx.narrator_state.record_activity(
            build_tool_call_activity(tool_name, 0, call_id, timestamp=datetime.now(timezone.utc))
        )
    arguments = json.dumps({"login_page_url": "https://portal.example.com/login", "reason": "Needs a sign-in."})

    await tools_module.request_credential_tool.on_invoke_tool(
        ToolContext(context=ctx, tool_name="request_credential", tool_call_id="call-ask", tool_arguments=arguments),
        arguments,
    )

    (card,) = _sent_cards(ctx)
    assert card.anchor_tool_call_id == ctx.credential_pause_anchor_tool_call_id == "call-ask"


async def _announce_ask(ctx: EmberContext) -> None:
    response = SimpleNamespace(output=[SimpleNamespace(name="request_credential")])
    await EmberRunHooks(ctx).on_llm_end(SimpleNamespace(context=ctx), MagicMock(), response)  # type: ignore[arg-type]


async def _invoke_ask_tool(ctx: EmberContext, login_page_url: str) -> None:
    await tools_module.request_credential_tool.on_invoke_tool(
        SimpleNamespace(context=ctx, tool_name="request_credential", run_config=None),  # type: ignore[arg-type]
        json.dumps({"login_page_url": login_page_url, "reason": "This site needs a sign-in."}),
    )


def test_the_ask_tool_is_registered_in_the_production_tool_set() -> None:
    """Every other test here invokes the tool object directly, so unregistering it would take the
    whole capability away without reddening one of them."""
    assert "request_credential" in {tool.name for tool in tools_module.NATIVE_TOOLS}


@pytest.mark.asyncio
@pytest.mark.parametrize(("tool_name", "arguments"), _RUN_TOOLS_GATED_ON_AN_OPEN_ASK)
async def test_a_run_tool_scheduled_ahead_of_the_ask_in_one_response_still_waits(
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    arguments: dict[str, Any],
) -> None:
    """Tool calls in one model response run as concurrent tasks in an order the model picks, so a
    gate armed only inside the ask's own coroutine is passed by whichever sibling is scheduled first."""
    ctx = _tool_ctx(
        monkeypatch,
        _SlowAnswerCache(credential_response_cache_key("org-1", "chat-1", "turn-1"), 0.25, "connected"),
    )
    _stub_credential_lookup(monkeypatch, _make_credential())
    await _announce_ask(ctx)
    finished: list[str] = []

    tool = {
        "run_blocks_and_collect_debug": tools_module.run_blocks_tool,
        "edit_block_and_run": tools_module.edit_block_and_run_tool,
        "update_and_run_blocks": tools_module.update_and_run_blocks_tool,
    }[tool_name]

    async def run() -> None:
        await tool.on_invoke_tool(
            SimpleNamespace(context=ctx, tool_name=tool_name, run_config=None), json.dumps(arguments)
        )  # type: ignore[arg-type]
        finished.append("run")

    async def ask() -> None:
        await _invoke_ask_tool(ctx, "https://portal.example.com/login")
        finished.append("ask")

    await asyncio.gather(run(), ask())

    # Without this the ask refuses instantly and the ordering is proven around a card that never
    # opened, which is the one shape the wrapper's release runs in.
    assert ctx.credential_pause_outcome == "connected"
    assert finished == ["ask", "run"]


@pytest.mark.asyncio
async def test_an_announced_ask_that_never_reaches_the_card_still_releases_the_waiting_run_tool(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Arming on the response means the gate closes before the ask can refuse, so every exit of the
    tool has to open it again or the sibling waits out the whole turn."""
    ctx = _tool_ctx(monkeypatch)
    await _announce_ask(ctx)

    async def ask() -> None:
        await _invoke_ask_tool(ctx, "not-a-url")

    await asyncio.wait_for(asyncio.gather(await_pending_credential_pause(ctx), ask()), timeout=5)

    assert ctx.request_policy.credential_ask_login_page_urls == []


def test_the_card_message_is_capped_and_stripped_before_the_user_sees_it() -> None:
    """`reason` is model-authored and leads the card, above the hostname. An unbounded one can push
    the site the credential is actually for off the viewport."""
    shouted = 'Connect your bank    login\n"now"' + "!" * 500

    safe = credential_pause_module.defang_card_text(shouted)

    assert len(safe) <= 200
    assert "\n" not in safe
    assert '"' not in safe


@pytest.mark.asyncio
async def test_a_repeat_ask_in_a_later_response_releases_the_gate_it_armed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A later response arms a fresh gate, so an ask that settles without releasing it parks every
    sibling on an Event no one owns until the turn times out."""
    ctx = _tool_ctx(monkeypatch, _answered_cache("skip"))

    await _announce_ask(ctx)
    await _invoke_ask_tool(ctx, "https://portal.example.com/login")

    await asyncio.wait_for(await_pending_credential_pause(ctx), timeout=1)


def _redacted_secret_policy(*site_urls: str) -> RequestPolicy:
    policy = RequestPolicy(user_provided_site_urls=list(site_urls))
    policy.apply_raw_secret_redacted_draft()
    return policy


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("site_urls", "handling", "model_url"),
    [
        ((), "redacted_draft", "https://portal.example.com/login"),
        (("https://portal.example.com/login",), "redacted_draft", "https://elsewhere.example.net/login"),
        (("https://portal.example.com/login",), "block", "https://portal.example.com/login"),
    ],
    ids=["no_user_url", "model_only_url", "blocked_turn"],
)
async def test_a_raw_secret_turn_opens_no_card_without_a_site_the_user_gave(
    monkeypatch: pytest.MonkeyPatch, site_urls: tuple[str, ...], handling: str, model_url: str
) -> None:
    ctx = _tool_ctx(monkeypatch, _answered_cache("connected", "cred_1"))
    ctx.client_supports_credential_generation = True
    ctx.request_policy = _redacted_secret_policy(*site_urls)
    ctx.request_policy.raw_secret_handling = handling

    result = await _ask(ctx, model_url)
    generate_result = await _ask(ctx, model_url, generate=True)

    assert result["ok"] is False
    assert generate_result == result
    ctx.stream.send.assert_not_awaited()
    assert ctx.credential_pause_used is False
    assert ctx.request_policy.credential_ask_login_page_urls == []


@pytest.mark.asyncio
async def test_a_raw_secret_turn_opens_no_authenticator_card(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = _tool_ctx(monkeypatch, _answered_cache("connected", "cred_1"))
    credential = wire_credential_vault(monkeypatch, PasswordCredential(username="u", password="p", totp=None))
    ctx.request_policy = _redacted_secret_policy("https://portal.example.com/login")
    ctx.request_policy.resolved_credentials = [credential]

    result = await _request_credential("https://portal.example.com/login", "Needs 2FA.", ctx, "cred_1")

    assert result["ok"] is False
    ctx.stream.send.assert_not_awaited()
    assert ctx.credential_totp_update_asked is False


_CardAnswer = tuple[Literal["connected", "skip", "signed_in", "unanswered", "start_sign_in"], str | None]
_SIGNED_IN_PORTAL = credential_pause_module.SignedInProfile(
    browser_profile_id="bp_signed_in",
    profile_name="Sign-in for portal.example.com",
    site="portal.example.com",
    cookie_count=2,
)


def _answer_each_card(
    cache: _FakeCache, answers: list[_CardAnswer]
) -> Callable[[EmberCredentialRequiredUpdate | EmberCredentialPauseResolvedUpdate], Awaitable[bool]]:
    """Answer each card through the resume route's own writer as it is sent."""
    pending = list(answers)

    async def send(
        card: EmberCredentialRequiredUpdate | EmberCredentialPauseResolvedUpdate,
    ) -> bool:
        if card.type != EmberStreamMessageType.CREDENTIAL_REQUIRED:
            return True
        action, credential_id = pending.pop(0)
        if action == "unanswered":
            return True
        if action == "start_sign_in":
            await credential_pause_module.start_manual_sign_in(
                cache,
                organization_id="org-1",
                workflow_copilot_chat_id="chat-1",
                turn_id=card.turn_id,
                resume_token=card.resume_token,
            )
            return True
        if action == "signed_in":
            # The Done route saves the profile and writes this response; saving a profile is not under test here.
            cache.store[credential_response_cache_key("org-1", "chat-1", card.turn_id)] = encode_credential_response(
                action, None, card.resume_token, signed_in=_SIGNED_IN_PORTAL
            )
            return True
        await resolve_credential_pause(
            cache,
            organization_id="org-1",
            workflow_copilot_chat_id="chat-1",
            turn_id=card.turn_id,
            resume_token=card.resume_token,
            action=action,
            credential_id=credential_id,
        )
        return True

    return send


async def _call_ask_tool(ctx: EmberContext, **arguments: object) -> dict[str, Any]:
    raw = await tools_module.request_credential_tool.on_invoke_tool(
        SimpleNamespace(context=ctx, tool_name="request_credential", run_config=None),  # type: ignore[arg-type]
        json.dumps({"login_page_url": "https://portal.example.com/login", "reason": "Needs 2FA.", **arguments}),
    )
    return json.loads(raw)


def _sent_cards(ctx: EmberContext) -> list[EmberCredentialRequiredUpdate]:
    sent = [call.args[0] for call in ctx.stream.send.await_args_list]
    return [frame for frame in sent if frame.type == EmberStreamMessageType.CREDENTIAL_REQUIRED]


def _sent_resolutions(ctx: EmberContext) -> list[EmberCredentialPauseResolvedUpdate]:
    sent = [call.args[0] for call in ctx.stream.send.await_args_list]
    return [frame for frame in sent if frame.type == EmberStreamMessageType.CREDENTIAL_PAUSE_RESOLVED]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("totp_after_save", "expected_status", "code_field_selector"),
    [
        (None, "saved_without_authenticator", None),
        ("fake-seed", "authenticator_added", None),
        (None, "saved_without_authenticator", "#otp-0"),
    ],
)
async def test_a_credential_with_no_authenticator_raises_an_update_card_naming_it(
    monkeypatch: pytest.MonkeyPatch, totp_after_save: str | None, expected_status: str, code_field_selector: str | None
) -> None:
    """The update answer grants nothing, success is read from the saved record, and an unbound code field is said."""

    async def no_binding(*_args: Any) -> str:
        return "`#otp-0` takes at most 1 characters, fewer than a code has."

    monkeypatch.setattr(credential_fill_module, "_bind_one_time_code_challenge", no_binding)
    cache = _FakeCache()
    ctx = _tool_ctx(monkeypatch, cache)
    credential = wire_credential_vault(monkeypatch, PasswordCredential(username="u", password="p", totp=None))
    app.CREDENTIAL_VAULT_SERVICES[CredentialVaultType.SKYVERN].get_credential_item.side_effect = [
        SimpleNamespace(
            name="authtest simple",
            credential=PasswordCredential(username="u", password="p", totp=None),
            login_sites=None,
        ),
        SimpleNamespace(
            name="authtest simple",
            credential=PasswordCredential(username="u", password="p", totp=totp_after_save),
            login_sites=None,
        ),
    ]
    ctx.request_policy.resolved_credentials = [credential]
    ctx.request_policy.live_page_admitted_urls = {"cred_1": "https://app.example.org/signin"}
    ctx.request_policy.credential_ask_login_page_urls = ["https://app.example.org/signin"]
    ctx.request_policy.allow_run_blocks = False
    policy_before = deepcopy(ctx.request_policy)
    ctx.stream.send = AsyncMock(side_effect=_answer_each_card(cache, [("connected", "cred_1")]))

    result = await _call_ask_tool(ctx, credential_id="cred_1", code_field_selector=code_field_selector)

    [card] = _sent_cards(ctx)
    assert (card.reason, card.credential_refs, card.login_page_urls, card.one_time_code_offer) == (
        "credential_missing_totp",
        ["cred_1"],
        ["https://portal.example.com/login"],
        False,
    )
    assert result.get("one_time_code_offered") is (False if code_field_selector else None)
    [resolved] = _sent_resolutions(ctx)
    assert (resolved.resume_token, resolved.outcome, resolved.credential_id) == (
        card.resume_token,
        "connected",
        "cred_1",
    )
    assert (result["status"], result["credential_id"]) == (expected_status, "cred_1")
    assert ctx.request_policy == policy_before
    assert ctx.credential_pause_outcome is None


@pytest.mark.asyncio
@pytest.mark.parametrize("email_code_setup", [False, True])
async def test_an_update_card_answered_with_another_credential_is_not_honored(
    monkeypatch: pytest.MonkeyPatch, email_code_setup: bool
) -> None:
    cache = _FakeCache()
    ctx = _tool_ctx(monkeypatch, cache)
    ctx.client_supports_credential_email_setup = True
    credential = wire_credential_vault(monkeypatch, PasswordCredential(username="u", password="p", totp=None))
    ctx.request_policy.resolved_credentials = [credential]
    policy_before = deepcopy(ctx.request_policy)
    app.DATABASE.credentials.get_credentials_by_ids = AsyncMock(return_value=[_make_credential("cred_1")])
    monkeypatch.setattr(app.AGENT_FUNCTION, "managed_address_setup", AgentFunction().managed_address_setup)
    answer_wrong = _answer_each_card(cache, [("connected", "cred_2")])
    answer_skip = _answer_each_card(cache, [("skip", None)])
    refusals: list[int] = []

    async def send(card: EmberCredentialRequiredUpdate | EmberCredentialPauseResolvedUpdate) -> bool:
        if card.type == EmberStreamMessageType.CREDENTIAL_REQUIRED:
            with pytest.raises(CredentialPauseRejection) as rejected:
                await answer_wrong(card)
            refusals.append(rejected.value.status_code)
        return await answer_skip(card)

    ctx.stream.send = AsyncMock(side_effect=send)

    result = await _call_ask_tool(ctx, credential_id="cred_1", email_code_setup=email_code_setup)

    assert (refusals, result["status"]) == ([status.HTTP_409_CONFLICT], "skipped")
    assert ctx.request_policy == policy_before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("on_answer", "status_after", "reason_after", "expected"),
    [
        ("use", "ready", None, ("answered", "ready", None)),
        ("use", "setup_required", "address_detached", ("answered", "setup_required", "address_detached")),
        ("use", "unavailable", "address_disabled", ("answered", "unavailable", "address_disabled")),
        ("use", "unavailable", "check_failed", ("answered", "unavailable", "check_failed")),
        ("use_while_reloading", "ready", None, ("answered", "ready", None)),
        ("lose_access", "ready", None, ("not_chosen", "unavailable", "login_not_accessible")),
        ("lose_permission", "ready", None, ("not_chosen", "unavailable", "login_not_accessible")),
        ("skip", "ready", None, ("skipped", "ready", None)),
        ("expire", "ready", None, ("unanswered", "ready", None)),
    ],
)
async def test_an_email_setup_card_chooses_the_login_only_when_the_user_answers_with_it(
    monkeypatch: pytest.MonkeyPatch,
    on_answer: str,
    status_after: str,
    reason_after: str | None,
    expected: tuple[str, str, str | None],
) -> None:
    """Catches binding a login the user skipped, lost access to, or left, and misreporting its address."""
    cache = _FakeCache()
    ctx = _tool_ctx(monkeypatch, cache)
    ctx.client_supports_credential_email_setup = True
    if on_answer == "expire":
        ctx.ember_config = EmberConfig(credential_pause_enabled=True, credential_pause_timeout_seconds=1)
    ctx.stream.is_disconnected = AsyncMock(return_value=on_answer == "use_while_reloading")
    ctx.client_supports_credential_pause_recovery = True
    ctx.credential_recovery_token_digest = credential_pause_module.credential_recovery_token_digest("a" * 64)
    ctx.request_policy.choose_credential(_make_credential("cred_earlier"))
    login = _make_credential("cred_1").model_copy(
        update={"has_totp_seed": False, "totp_type": TotpType.EMAIL, "totp_identifier": "box-1@example.test"}
    )
    _stub_credential_lookup(monkeypatch, login)
    setup = ManagedAddressSetup(status="setup_required")

    async def managed_address_setup(*_: object) -> ManagedAddressSetup:
        return setup

    monkeypatch.setattr(app.AGENT_FUNCTION, "managed_address_setup", managed_address_setup)
    policy_before = deepcopy(ctx.request_policy)
    checked: list[EmberCredentialResponseResult] = []
    after_reload: list[EmberCredentialRequiredUpdate] = []

    async def send(card: EmberCredentialRequiredUpdate | EmberCredentialPauseResolvedUpdate) -> bool:
        nonlocal setup
        if card.type != EmberStreamMessageType.CREDENTIAL_REQUIRED:
            return True
        checked.append(
            await ember_credential_response(
                _response_request(action="check_email_setup", resume_token=card.resume_token, credential_id="cred_2"),
                organization=SimpleNamespace(organization_id="org-1"),
            )
        )
        after_reload.extend(
            await credential_pause_module.pending_credential_requests("org-1", "chat-1", ["turn-1"], "a" * 64)
        )
        setup = ManagedAddressSetup(status=status_after, reason=reason_after)
        if on_answer != "expire":
            answer = ("skip", None) if on_answer == "skip" else ("connected", "cred_1")
            await _answer_each_card(cache, [answer])(card)
        if on_answer == "lose_access":
            app.DATABASE.credentials.get_credentials_by_ids = AsyncMock(return_value=[])
        elif on_answer == "lose_permission":
            refuse = AsyncMock(side_effect=PermissionError("folder"))
            monkeypatch.setattr(app.AGENT_FUNCTION, "enforce_credential_use", refuse)
        return True

    ctx.stream.send = AsyncMock(side_effect=send)

    result = await _call_ask_tool(ctx, credential_id="cred_1", email_code_setup=True)

    [card] = _sent_cards(ctx)
    assert (card.reason, card.credential_refs) == ("credential_email_setup", ["cred_1"])
    assert after_reload == [card]
    [read] = checked
    assert (read.result, read.email_setup) == (
        "email_setup",
        ManagedAddressSetup(status="setup_required", code_method="email"),
    )
    reported = result["email_code_setup"]
    assert (result["status"], reported["setup_status"], reported["reason"]) == expected
    assert "box-1@example.test" not in json.dumps(result) + card.model_dump_json() + read.model_dump_json()
    if result["status"] != "answered":
        assert ctx.request_policy == policy_before
        assert credential_pause_module.credential_pause_receipt(ctx) is None
    else:
        assert ctx.request_policy.current_turn_named_credential_ids == {"cred_1"}
        assert ctx.request_policy.latest_chosen_credential_id() == "cred_1"
        assert ctx.request_policy.live_page_admitted_urls == policy_before.live_page_admitted_urls
        assert ctx.credential_pause_used
        assert credential_pause_module.credential_pause_receipt(ctx)["credentialId"] == "cred_1"
    if on_answer == "expire":
        on_answer = "use"
        assert (await _call_ask_tool(ctx, credential_id="cred_1", email_code_setup=True))["status"] == "answered"


@pytest.mark.asyncio
async def test_an_update_ask_waits_out_a_card_already_on_screen(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = _tool_ctx(monkeypatch)
    credential = wire_credential_vault(monkeypatch, PasswordCredential(username="u", password="p", totp=None))
    ctx.request_policy.resolved_credentials = [credential]
    ctx.credential_ask_in_flight = True

    result = await _request_credential("https://portal.example.com/login", "Needs 2FA.", ctx, "cred_1")

    assert result["status"] == "already_asked"
    ctx.stream.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_update_card_after_a_pick_waits_for_its_own_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both cards share the turn's response key, so the update card must not read the pick's answer."""
    cache = _FakeCache()
    ctx = _tool_ctx(monkeypatch, cache)
    wire_credential_vault(monkeypatch, PasswordCredential(username="u", password="p", totp=None))
    ctx.stream.send = AsyncMock(side_effect=_answer_each_card(cache, [("connected", "cred_1"), ("skip", None)]))

    picked = await _call_ask_tool(ctx)
    ctx.last_test_ok = False
    update = await _call_ask_tool(ctx, credential_id="cred_1")
    repeat = await _call_ask_tool(ctx, credential_id="cred_1")

    assert [picked["status"], update["status"], repeat["status"]] == ["connected", "skipped", "already_asked"]
    assert "outcome" not in repeat
    assert [card.reason for card in _sent_cards(ctx)] == ["login_credentials_unresolved", "credential_missing_totp"]
    assert (ctx.credential_pause_outcome, ctx.credential_pause_connected_credential_id) == ("connected", "cred_1")
    assert ctx.last_test_ok is False


@pytest.mark.asyncio
async def test_a_pick_card_carries_the_one_login_the_user_named_and_an_update_card_does_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = _FakeCache()
    ctx = _tool_ctx(monkeypatch, cache)
    credential = wire_credential_vault(monkeypatch, PasswordCredential(username="u", password="p", totp=None))
    ctx.request_policy.choose_credential(credential)
    ctx.vault_login_uris_by_credential_id["cred_1"] = []
    ctx.stream.send = AsyncMock(side_effect=_answer_each_card(cache, [("connected", "cred_1"), ("skip", None)]))

    await _call_ask_tool(ctx)
    await _call_ask_tool(ctx, credential_id="cred_1")

    assert [card.named_credential_id for card in _sent_cards(ctx)] == ["cred_1", None]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("saved_url", "confirmed_url", "vault_sites", "offered"),
    [
        ("https://other.example.com/login", None, [], None),
        (None, "https://other.example.com/login", [], None),
        (None, None, ["https://other.example.org"], None),
        (None, None, None, None),
        ("https://portal.example.com/account", "https://portal.example.com/login", ["example.com"], "cred_1"),
    ],
    ids=[
        "saved_for_another_site",
        "confirmed_for_another_site",
        "vault_names_another_site",
        "vault_unreadable",
        "same_site",
    ],
)
async def test_a_named_login_known_for_another_site_is_left_to_the_picker(
    monkeypatch: pytest.MonkeyPatch,
    saved_url: str | None,
    confirmed_url: str | None,
    vault_sites: list[str] | None,
    offered: str | None,
) -> None:
    ctx = _tool_ctx(monkeypatch, _answered_cache("skip"))
    if vault_sites is not None:
        ctx.vault_login_uris_by_credential_id["cred_1"] = vault_sites
    ctx.request_policy.current_turn_named_credential_ids = {"cred_1"}
    ctx.request_policy.resolved_credentials = [_make_credential().model_copy(update={"tested_url": saved_url})]
    if confirmed_url:
        ctx.request_policy.live_page_admitted_urls["cred_1"] = confirmed_url

    await _ask(ctx, "https://portal.example.com/login")

    assert [card.named_credential_id for card in _sent_cards(ctx)] == [offered]


@pytest.mark.asyncio
async def test_denied_vault_site_read_leaves_a_named_login_to_the_picker(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = _tool_ctx(monkeypatch, _answered_cache("skip"))
    ctx.request_policy.current_turn_named_credential_ids = {"cred_1"}
    monkeypatch.setattr(
        credential_fill_module,
        "_read_vault_named_sites",
        AsyncMock(side_effect=PermissionError("credential not accessible")),
    )

    await _ask(ctx, "https://portal.example.com/login")

    assert [card.named_credential_id for card in _sent_cards(ctx)] == [None]


@pytest.mark.asyncio
@pytest.mark.parametrize("carried_as", ["approval", "proposal"])
async def test_a_login_carried_in_for_another_site_is_left_to_the_picker_when_named_again(
    monkeypatch: pytest.MonkeyPatch, carried_as: str
) -> None:
    ctx = _tool_ctx(monkeypatch, _answered_cache("skip"))
    ctx.vault_login_uris_by_credential_id["cred_1"] = []
    policy = ctx.request_policy
    policy.resolved_credentials = [_make_credential()]
    _stub_credential_lookup(monkeypatch, _make_credential())
    earlier = StructuredContext()
    other_site = "https://other.example.com/login"
    if carried_as == "approval":
        earlier.approved_credentials = [ApprovedCredential(credential_id="cred_1", admitted_url=other_site)]
        seed = _seed_prior_approved_credentials
    else:
        earlier.proposed_credential = ProposedCredential(credential_id="cred_1", admitted_url=other_site)
        seed = _seed_proposed_credential
    await seed(policy, organization_id="org-1", global_llm_context=earlier.to_json_str())
    # What resolving a re-named carried credential does before any card is built.
    policy.live_page_admitted_urls.pop("cred_1")
    policy.current_turn_named_credential_ids = {"cred_1"}

    await _ask(ctx, "https://portal.example.com/login")

    assert [card.named_credential_id for card in _sent_cards(ctx)] == [None]


@pytest.mark.asyncio
async def test_an_update_ask_leaves_the_pick_budget_for_a_later_card(monkeypatch: pytest.MonkeyPatch) -> None:
    cache = _FakeCache()
    ctx = _tool_ctx(monkeypatch, cache)
    credential = wire_credential_vault(monkeypatch, PasswordCredential(username="u", password="p", totp=None))
    ctx.request_policy.resolved_credentials = [credential]
    ctx.stream.send = AsyncMock(side_effect=_answer_each_card(cache, [("skip", None), ("connected", "cred_1")]))

    update = await _call_ask_tool(ctx, credential_id="cred_1")
    run_card_ready = credential_pause_module.credential_pause_transport_ready(ctx, ctx.ember_config)
    picked = await _call_ask_tool(ctx)

    assert [update["status"], picked["status"]] == ["skipped", "connected"]
    assert run_card_ready is True
    assert [card.reason for card in _sent_cards(ctx)] == ["credential_missing_totp", "login_credentials_unresolved"]


@pytest.mark.asyncio
async def test_an_answer_without_a_resume_token_resolves_no_card(monkeypatch: pytest.MonkeyPatch) -> None:
    cache = _FakeCache()
    key = credential_response_cache_key("org-1", "chat-1", "turn-1")
    cache.store[key] = json.dumps({"action": "connected", "credential_id": "cred_1"})
    monkeypatch.setattr(credential_pause_module.app._inst, "CACHE", cache, raising=False)

    assert (
        await credential_pause_module._try_resolve_credential_response(key, "org-1", "tok-1", cache=cache) == "pending"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "status", "resolved_outcomes"),
    [("skip", "skipped", ["skipped"]), ("timeout", "unanswered", []), ("unsupported_client", "unavailable", [])],
)
async def test_a_raw_secret_card_keeps_the_typed_non_connect_outcomes(
    monkeypatch: pytest.MonkeyPatch, answer: str, status: str, resolved_outcomes: list[str]
) -> None:
    ctx = _tool_ctx(monkeypatch, _answered_cache("skip") if answer == "skip" else None)
    ctx.request_policy = _redacted_secret_policy("https://portal.example.com/login")
    if answer == "timeout":
        ctx.ember_config = EmberConfig(credential_pause_enabled=True, credential_pause_timeout_seconds=0)
    if answer == "unsupported_client":
        ctx.client_supports_credential_pause = False

    result = await _ask(ctx)

    assert result["status"] == status
    assert ctx.request_policy.allow_run_blocks is True
    assert ctx.request_policy.current_turn_named_credential_ids == set()
    assert [frame.outcome for frame in _sent_resolutions(ctx)] == resolved_outcomes


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("secrets", "resolved", "expected"),
    [
        pytest.param(
            PasswordCredential(username="u", password="p", totp="fake-seed"),
            True,
            {"ok": True, "status": "has_code_method", "method": "authenticator"},
            id="authenticator",
        ),
        pytest.param(
            PasswordCredential(
                username="u", password="p", totp=None, totp_type=TotpType.EMAIL, totp_identifier="otp@example.com"
            ),
            True,
            {"ok": True, "status": "has_code_method", "method": "email_or_text"},
            id="email-otp",
        ),
        pytest.param(
            PasswordCredential(username="u", password="p", totp=None),
            False,
            {"ok": False},
            id="not-in-this-organization",
        ),
    ],
)
async def test_no_update_card_for_a_credential_with_a_code_method_or_outside_the_organization(
    monkeypatch: pytest.MonkeyPatch, secrets: PasswordCredential, resolved: bool, expected: dict[str, Any]
) -> None:
    ctx = _tool_ctx(monkeypatch)
    credential = wire_credential_vault(monkeypatch, secrets)
    ctx.request_policy.resolved_credentials = [credential] if resolved else []
    if not resolved:
        monkeypatch.setattr(credential_fill_module, "load_credentials", AsyncMock(return_value=[]))

    result = await _call_ask_tool(ctx, credential_id="cred_1")

    assert {key: result[key] for key in expected} == expected
    ctx.stream.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_authenticator_code_method_names_the_fill_tool_only_when_the_turn_has_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    results = []
    for native_tool_names in ((CREDENTIAL_FILL_TOOL_NAME,), ()):
        ctx = _tool_ctx(monkeypatch)
        ctx.eval_native_tool_names = native_tool_names
        secrets = PasswordCredential(username="u", password="p", totp="fake-seed")
        ctx.request_policy.resolved_credentials = [wire_credential_vault(monkeypatch, secrets)]
        results.append(await _call_ask_tool(ctx, credential_id="cred_1"))
    with_tool, without_tool = results

    assert (without_tool["ok"], without_tool["status"], without_tool["method"]) == (
        True,
        "has_code_method",
        "authenticator",
    )
    assert without_tool["detail"]
    assert {key: value for key, value in with_tool.items() if key != "next"} == without_tool
    assert with_tool["next"]


_IDP_ORIGIN = "https://idp.example.test"


_PENDING = CredentialOriginRecovery(_IDP_ORIGIN, "pending", refused_credential_id="cred_service")


def _idp_credential(credential_id: str = "cred_idp") -> Credential:
    return _make_credential(credential_id, "Provider Login").model_copy(update={"tested_url": f"{_IDP_ORIGIN}/login"})


def _recovery_ctx(monkeypatch: pytest.MonkeyPatch, cache: _FakeCache) -> EmberContext:
    ctx = _tool_ctx(monkeypatch, cache)
    ctx.credential_pause_used = True
    ctx.credential_pause_outcome = "connected"
    ctx.credential_origin_recovery = _PENDING
    ctx.blocker_signal = EmberToolBlockerSignal(
        blocker_kind="authority_denied",
        agent_steering_text="Ask for a login on the provider.",
        user_facing_reason="The sign-in continues on another site.",
        recovery_hint="ask_user_clarifying",
        internal_reason_code=CREDENTIAL_ORIGIN_RECOVERY_PENDING_REASON_CODE,
        renders_final_reply=False,
    )
    return ctx


def _assert_declined(ctx: EmberContext, result: dict[str, Any], status: str) -> None:
    assert result["status"] == status
    assert ctx.credential_origin_recovery == replace(_PENDING, state="declined")
    declined = ctx.blocker_signal
    assert declined.internal_reason_code == CREDENTIAL_ORIGIN_RECOVERY_DECLINED_REASON_CODE
    assert CREDENTIAL_ORIGIN_RECOVERY_PENDING_REASON_CODE not in {
        signal.internal_reason_code for signal in ctx.tool_blocker_signals
    }
    assert declined.preserves_workflow_draft is True
    for tool_name in ("update_workflow", "run_blocks_and_collect_debug", "edit_block_and_run", "update_and_run_blocks"):
        assert _authority_tool_error(ctx, tool_name) is None
    models_own_report = AgentResult(user_response="Ran it; it failed.", updated_workflow=None, global_llm_context=None)
    assert _finalize_result_with_blocker_override(ctx, models_own_report) is models_own_report
    assert _IDP_ORIGIN in result["next"]  # nosemgrep: incomplete-url-substring-sanitization


@pytest.mark.asyncio
@pytest.mark.parametrize("connect_first", [True, False], ids=["after_a_connect", "while_pending"])
@pytest.mark.parametrize(
    "later_ask_url",
    ["https://idp.provider.com/login", "https://login.provider.com/login"],
    ids=["same_origin", "same_site"],
)
async def test_a_pick_ask_on_a_recovery_site_keeps_its_admission_check_before_and_after_a_connect(
    monkeypatch: pytest.MonkeyPatch, later_ask_url: str, connect_first: bool
) -> None:
    # A registrable domain, unlike .test, so a sibling host shares the recovery's site.
    provider = "https://idp.provider.com"
    cache = _FakeCache()
    ctx = _recovery_ctx(monkeypatch, cache)
    ctx.credential_origin_recovery = CredentialOriginRecovery(provider, "pending", refused_credential_id="cred_service")
    refused = _make_credential("cred_service").model_copy(update={"tested_url": "https://portal.example.com/login"})
    provider_login = _make_credential("cred_idp", "Provider Login").model_copy(
        update={"tested_url": f"{provider}/login"}
    )
    logins = [provider_login, refused]
    monkeypatch.setattr(
        credential_pause_module.app,
        "DATABASE",
        SimpleNamespace(
            credentials=SimpleNamespace(
                get_credentials_by_ids=AsyncMock(
                    side_effect=lambda ids, **_: [login for login in logins if login.credential_id in ids]
                ),
                get_credential=AsyncMock(return_value=None),
            )
        ),
    )
    answers: list[_CardAnswer] = [("connected", "cred_idp")] if connect_first else []
    ctx.stream.send = AsyncMock(side_effect=_answer_each_card(cache, [*answers, ("connected", "cred_service")]))

    if connect_first:
        result = await _ask(ctx, f"{provider}/login?state=opaque-state#fragment")

        assert result["status"] == "connected"
        assert result["credential_id"] == "cred_idp"
        [card] = _sent_cards(ctx)
        assert card.login_page_urls == [f"{provider}/login"]
        assert ctx.request_policy.live_page_admitted_urls["cred_idp"] == f"{provider}/login"
        assert ctx.credential_origin_recovery is None
        assert ctx.blocker_signal is None

    again = await _ask(ctx, later_ask_url)

    assert again["status"] == "connected_other_site"
    assert [resolved.outcome for resolved in _sent_resolutions(ctx)][-1] == "not_admitted"
    assert "cred_service" not in ctx.request_policy.live_page_admitted_urls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("steps", "later_origin", "picked"),
    [
        (
            [
                ("refuse", "https://a.provider.com", "cred_a"),
                ("card", "https://a.provider.com", "cred_b"),
                ("refuse", "https://b.provider.com", "cred_d"),
                ("card", "https://b.provider.com", "cred_e"),
            ],
            "https://b.provider.com",
            "cred_d",
        ),
        (
            [
                ("refuse", "https://a.provider.com", "cred_a"),
                ("card", "https://a.provider.com", "cred_b"),
                ("refuse", "https://a.provider.com", "cred_d"),
                ("card", "https://a.provider.com", "cred_b"),
            ],
            "https://a.provider.com",
            "cred_a",
        ),
        (
            [
                ("refuse", "https://a.provider.com", "cred_a"),
                ("card", "https://a.provider.com", "cred_b"),
                ("refuse", "https://b.provider.com", "cred_d"),
            ],
            "https://a.provider.com",
            "cred_a",
        ),
        (
            [
                ("refuse", "https://idp.other.com", "cred_x"),
                ("refuse", "https://b.provider.com", "cred_d"),
                ("card", "https://idp.other.com", "cred_o"),
            ],
            "https://b.provider.com",
            "cred_d",
        ),
    ],
    ids=["sibling_origins", "same_origin_twice", "sibling_still_pending", "refused_while_another_site_pending"],
)
async def test_a_later_card_on_a_recovery_site_never_admits_a_login_refused_anywhere_on_it(
    monkeypatch: pytest.MonkeyPatch,
    steps: list[tuple[Literal["refuse", "card"], str, str]],
    later_origin: str,
    picked: str,
) -> None:
    cache = _FakeCache()
    ctx = _tool_ctx(monkeypatch, cache)
    # The refused logins are saved on the provider's own site, so only the refusal can keep them off it.
    logins = {
        "cred_a": _make_credential("cred_a").model_copy(update={"tested_url": "https://login.provider.com/a"}),
        "cred_d": _make_credential("cred_d").model_copy(update={"tested_url": "https://login.provider.com/d"}),
        "cred_b": _make_credential("cred_b").model_copy(update={"tested_url": "https://a.provider.com/login"}),
        "cred_e": _make_credential("cred_e").model_copy(update={"tested_url": "https://b.provider.com/login"}),
        "cred_o": _make_credential("cred_o").model_copy(update={"tested_url": "https://idp.other.com/login"}),
    }
    monkeypatch.setattr(
        credential_pause_module.app,
        "DATABASE",
        SimpleNamespace(
            credentials=SimpleNamespace(
                get_credentials_by_ids=AsyncMock(side_effect=lambda ids, **_: [logins[i] for i in ids if i in logins]),
                get_credential=AsyncMock(return_value=None),
            )
        ),
    )
    answers: list[_CardAnswer] = [("connected", login) for step, _, login in steps if step == "card"]
    ctx.stream.send = AsyncMock(side_effect=_answer_each_card(cache, [*answers, ("connected", picked)]))
    for step, origin, login in steps:
        if step == "refuse":
            credential_fill_module._start_credential_origin_recovery(ctx, origin, login)
        else:
            assert (await _ask(ctx, f"{origin}/login"))["credential_id"] == login

    later = await _ask(ctx, f"{later_origin}/login")

    assert later["status"] == "connected_other_site"
    assert picked not in ctx.request_policy.live_page_admitted_urls


@pytest.mark.asyncio
async def test_a_card_for_another_site_after_a_declined_recovery_still_offers_signing_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = _FakeCache()
    ctx = _recovery_ctx(monkeypatch, cache)
    ctx.browser_session_id = "pbs_debug"
    _stub_credential_lookup(monkeypatch, _make_credential())
    ctx.stream.send = AsyncMock(side_effect=_answer_each_card(cache, [("skip", None), ("skip", None)]))

    _assert_declined(ctx, await _ask(ctx, f"{_IDP_ORIGIN}/login"), "skipped")
    await _ask(ctx, "https://portal.example.com/login")

    recovery_card, other_site_card = _sent_cards(ctx)
    assert recovery_card.sign_in_browser_session_id is None
    assert other_site_card.sign_in_browser_session_id == "pbs_debug"


@pytest.mark.asyncio
async def test_a_retry_after_a_declined_origin_recovery_opens_a_card_that_keeps_its_admission_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = _FakeCache()
    ctx = _recovery_ctx(monkeypatch, cache)
    _stub_credential_lookup(monkeypatch, _idp_credential())
    ctx.stream.send = AsyncMock(side_effect=_answer_each_card(cache, [("skip", None), ("connected", "cred_idp")]))

    _assert_declined(ctx, await _ask(ctx, f"{_IDP_ORIGIN}/login"), "skipped")
    again = await _ask(ctx, f"{_IDP_ORIGIN}/login")

    assert again["status"] == "connected"
    assert [card.credential_refs for card in _sent_cards(ctx)] == [[], []]
    assert ctx.request_policy.live_page_admitted_urls == {"cred_idp": f"{_IDP_ORIGIN}/login"}
    assert ctx.credential_origin_recovery is None
    assert ctx.blocker_signal is None


@pytest.mark.asyncio
async def test_a_connected_credential_whose_own_site_differs_is_not_rebound_to_the_recovery_origin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _recovery_ctx(monkeypatch, _answered_cache("connected", "cred_1"))
    ctx.request_policy.current_turn_named_credential_ids = {"cred_1"}
    service = _make_credential().model_copy(update={"tested_url": "https://portal.example.com/login"})
    _stub_credential_lookup(monkeypatch, service)

    result = await _ask(ctx, f"{_IDP_ORIGIN}/login")

    [card] = _sent_cards(ctx)
    [resolved] = _sent_resolutions(ctx)
    assert (resolved.resume_token, resolved.outcome, resolved.credential_id) == (
        card.resume_token,
        "not_admitted",
        None,
    )
    assert "cred_1" not in ctx.request_policy.live_page_admitted_urls
    assert ctx.credential_pause_connected_credential_id is None
    assert ctx.credential_pause_outcome == "not_admitted"
    _assert_declined(ctx, result, "connected_other_site")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("connected", "vault_row"),
    [
        (_idp_credential("cred_service"), None),
        (_make_credential("cred_blank"), None),
        (_idp_credential(), AsyncMock(side_effect=RuntimeError("vault unavailable"))),
    ],
    ids=["refused_credential", "no_site_evidence", "vault_read_error"],
)
async def test_origin_recovery_admits_no_credential_it_cannot_place_on_the_provider(
    monkeypatch: pytest.MonkeyPatch, connected: Credential, vault_row: AsyncMock | None
) -> None:
    ctx = _recovery_ctx(monkeypatch, _answered_cache("connected", connected.credential_id))
    _stub_credential_lookup(monkeypatch, connected, vault_row)

    result = await _ask(ctx, f"{_IDP_ORIGIN}/login")

    assert [card.credential_refs for card in _sent_cards(ctx)] == [[]]
    assert connected.credential_id not in ctx.request_policy.live_page_admitted_urls
    assert ctx.credential_pause_outcome == "not_admitted"
    _assert_declined(ctx, result, "connected_other_site")


@pytest.mark.asyncio
async def test_denied_vault_site_read_does_not_abort_origin_recovery(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = _recovery_ctx(monkeypatch, _answered_cache("connected", "cred_idp"))
    monkeypatch.setattr(
        credential_fill_module,
        "_read_vault_named_sites",
        AsyncMock(side_effect=PermissionError("credential not accessible")),
    )
    _stub_credential_lookup(monkeypatch, _idp_credential())
    monkeypatch.setattr(
        credential_pause_module.app.DATABASE,
        "workflow_params",
        SimpleNamespace(record_pending_ember_turn_credential_resume=AsyncMock()),
        raising=False,
    )

    result = await _ask(ctx, f"{_IDP_ORIGIN}/login")

    assert ctx.credential_pause_outcome == "not_admitted"
    _assert_declined(ctx, result, "connected_other_site")


@pytest.mark.asyncio
async def test_a_recovery_connect_keeps_the_named_service_login_approved_beside_the_provider_login(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _recovery_ctx(monkeypatch, _answered_cache("connected", "cred_idp"))
    ctx.block_authoring_policy = BlockAuthoringPolicy.CODE_ONLY_BROWSER
    service = _make_credential("cred_service").model_copy(update={"tested_url": "https://portal.example.com/login"})
    policy = ctx.request_policy
    policy.resolved_credentials = [service]
    policy.current_turn_named_credential_ids = {"cred_service"}
    policy.persisted_workflow_credential_ids = ["cred_service"]
    _stub_credential_lookup(monkeypatch, _idp_credential())

    result = await _ask(ctx, f"{_IDP_ORIGIN}/login")

    assert result["status"] == "connected"
    grants = {
        credential_id: (await credential_fill_module._credential_fill_origin_grant(ctx, credential_id))[0]
        for credential_id in ("cred_service", "cred_idp")
    }
    assert grants["cred_service"].intended_url == "https://portal.example.com/login"
    assert grants["cred_idp"].intended_url == f"{_IDP_ORIGIN}/login"
    approved = StructuredContext.from_json_str(record_approved_credentials_in_global_llm_context(ctx, None))
    assert {record.credential_id for record in approved.approved_credentials} == {"cred_service", "cred_idp"}


@pytest.mark.asyncio
async def test_a_card_that_raises_declines_origin_recovery(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = _recovery_ctx(monkeypatch, _FakeCache())
    monkeypatch.setattr(
        credential_fill_module, "request_credential_pause", AsyncMock(side_effect=RuntimeError("stream closed"))
    )

    with pytest.raises(RuntimeError, match="stream closed"):
        await _ask(ctx, f"{_IDP_ORIGIN}/login")

    assert ctx.credential_origin_recovery == replace(_PENDING, state="declined")
    assert ctx.blocker_signal.internal_reason_code == CREDENTIAL_ORIGIN_RECOVERY_DECLINED_REASON_CODE


@pytest.mark.asyncio
async def test_a_connect_that_resolves_no_credential_declines_origin_recovery(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = _recovery_ctx(monkeypatch, _FakeCache())
    monkeypatch.setattr(
        credential_fill_module,
        "request_credential_pause",
        AsyncMock(return_value=CredentialPauseResolution(action="connected")),
    )

    result = await _ask(ctx, f"{_IDP_ORIGIN}/login")

    _assert_declined(ctx, result, "connected_unresolved")


@pytest.mark.asyncio
async def test_origin_recovery_declines_when_the_card_cannot_be_shown(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = _recovery_ctx(monkeypatch, _FakeCache())
    ctx.client_supports_credential_pause = False

    with capture_logs() as logs:
        result = await _ask(ctx, f"{_IDP_ORIGIN}/login")

    assert "ember_credential_card_unavailable" in {entry["event"] for entry in logs}
    ctx.stream.send.assert_not_awaited()
    assert ctx.credential_pause_used is True
    _assert_declined(ctx, result, "unavailable")


@pytest.mark.asyncio
async def test_a_card_for_another_origin_leaves_origin_recovery_pending(monkeypatch: pytest.MonkeyPatch) -> None:
    ctx = _recovery_ctx(monkeypatch, _answered_cache("connected", "cred_1"))
    ctx.credential_pause_used = False
    _stub_credential_lookup(monkeypatch, _make_credential())

    result = await _ask(ctx, "https://portal.example.com/login")

    assert result["status"] == "connected"
    assert ctx.credential_origin_recovery == _PENDING
    assert ctx.blocker_signal.internal_reason_code == CREDENTIAL_ORIGIN_RECOVERY_PENDING_REASON_CODE


@pytest.mark.asyncio
async def test_origin_recovery_raises_no_second_card_while_one_is_in_flight(monkeypatch: pytest.MonkeyPatch) -> None:
    cache = _FakeCache()
    ctx = _recovery_ctx(monkeypatch, cache)
    _stub_credential_lookup(monkeypatch, _idp_credential())
    ctx.stream.send = AsyncMock(side_effect=_answer_each_card(cache, [("connected", "cred_idp")]))
    ctx.credential_ask_in_flight = True

    result = await _ask(ctx, f"{_IDP_ORIGIN}/login")

    assert result["status"] == "already_asked"
    ctx.stream.send.assert_not_awaited()
    assert ctx.credential_origin_recovery == _PENDING
    assert ctx.credential_origin_refusals == set()


@pytest.mark.asyncio
@pytest.mark.parametrize("rejected_by_site", [False, True])
async def test_an_authenticator_update_ask_for_another_login_neither_spends_nor_resolves_origin_recovery(
    monkeypatch: pytest.MonkeyPatch, rejected_by_site: bool
) -> None:
    cache = _FakeCache()
    ctx = _recovery_ctx(monkeypatch, cache)
    other = wire_credential_vault(
        monkeypatch, PasswordCredential(username="u", password="p", totp=None), credential_id="cred_other"
    )
    ctx.request_policy.resolved_credentials = [other]
    ctx.stream.send = AsyncMock(side_effect=_answer_each_card(cache, [("skip", None)]))

    await _request_credential(
        f"{_IDP_ORIGIN}/login", "Add 2FA.", ctx, credential_id="cred_other", rejected_by_site=rejected_by_site
    )

    [card] = _sent_cards(ctx)
    assert card.credential_refs == ["cred_other"]
    assert ctx.credential_origin_recovery == _PENDING
    assert ctx.credential_origin_refusals == set()


@pytest.mark.usefixtures("card_clock")
@pytest.mark.asyncio
@pytest.mark.parametrize(("answer", "status"), [("skip", "skipped"), (None, "unanswered")])
async def test_a_declined_origin_recovery_ends_the_turn_naming_the_missing_login(
    monkeypatch: pytest.MonkeyPatch, answer: str | None, status: str
) -> None:
    ctx = _recovery_ctx(monkeypatch, _answered_cache(answer) if answer else _FakeCache())
    ctx.ember_config = EmberConfig(credential_pause_enabled=True, credential_pause_timeout_seconds=1)

    result = await _ask(ctx, f"{_IDP_ORIGIN}/login")

    assert len(_sent_cards(ctx)) == 1
    _assert_declined(ctx, result, status)


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["pending", "declined"])
async def test_a_run_derived_pause_does_not_reopen_the_card_during_origin_recovery(
    monkeypatch: pytest.MonkeyPatch, state: CredentialOriginRecoveryState
) -> None:
    ctx = _recovery_ctx(monkeypatch, _answered_cache("connected", "cred_1"))
    ctx.credential_origin_recovery = replace(_PENDING, state=state)
    ctx.credential_pause_used = False
    ctx.latest_diagnosis_repair_contract = make_missing_credential_ask_contract()
    ctx.request_policy.login_page_urls = [f"{_IDP_ORIGIN}/login"]
    _stub_credential_lookup(monkeypatch, _make_credential())

    resume = await maybe_credential_pause(ctx, _fake_result(), ctx.stream, ctx.ember_config)

    assert resume is None
    ctx.stream.send.assert_not_awaited()
    assert "cred_1" not in ctx.request_policy.live_page_admitted_urls


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answer", "expected_status"),
    [(("connected", "cred_1"), "updated"), (("skip", None), "skipped")],
)
async def test_a_site_rejected_credential_gets_an_update_card_after_a_pick_even_with_an_authenticator(
    monkeypatch: pytest.MonkeyPatch, answer: _CardAnswer, expected_status: str
) -> None:
    cache = _FakeCache()
    ctx = _tool_ctx(monkeypatch, cache)
    wire_credential_vault(monkeypatch, PasswordCredential(username="u", password="p", totp="wrong-seed"))
    ctx.stream.send = AsyncMock(side_effect=_answer_each_card(cache, [("connected", "cred_1"), answer]))

    picked = await _call_ask_tool(ctx)
    policy_before = deepcopy(ctx.request_policy)
    update = await _call_ask_tool(ctx, credential_id="cred_1", rejected_by_site=True)

    assert (picked["status"], update["status"]) == ("connected", expected_status)
    assert [(card.reason, card.credential_refs) for card in _sent_cards(ctx)][1] == (
        "credential_rejected_by_site",
        ["cred_1"],
    )
    assert ctx.request_policy == policy_before
    assert ctx.credential_pause_outcome == "connected"
    assert (await _call_ask_tool(ctx, credential_id="cred_1", rejected_by_site=True))["status"] == "already_asked"


@pytest.mark.asyncio
@pytest.mark.parametrize("vault_type", [CredentialVaultType.ONEPASSWORD, CredentialVaultType.BITWARDEN_CONNECTED])
@pytest.mark.parametrize("rejected_by_site", [True, False])
async def test_a_login_imported_from_an_external_vault_gets_no_update_card(
    monkeypatch: pytest.MonkeyPatch, vault_type: CredentialVaultType, rejected_by_site: bool
) -> None:
    cache = _FakeCache()
    ctx = _tool_ctx(monkeypatch, cache)
    credential = wire_credential_vault(
        monkeypatch, PasswordCredential(username="u", password="p", totp=None), vault_type=vault_type
    )
    ctx.request_policy.resolved_credentials = [credential]
    ctx.latest_diagnosis_repair_contract = _repair_contract(
        RepairNextAction.ASK, DiagnosisFailureType.MISSING_CREDENTIAL_OR_INIT
    )
    ctx.stream.send = AsyncMock(side_effect=_answer_each_card(cache, [("skip", None)]))

    result = await _call_ask_tool(ctx, credential_id="cred_1", rejected_by_site=rejected_by_site)

    assert result["ok"] is False
    assert "updates it in" in result["error"]
    assert _sent_cards(ctx) == []


@pytest.mark.asyncio
async def test_a_saved_workflow_binding_the_chat_never_named_can_open_the_update_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = _FakeCache()
    ctx = _tool_ctx(monkeypatch, cache)
    wire_credential_vault(monkeypatch, PasswordCredential(username="u", password="p", totp="wrong-seed"))
    ctx.request_policy.resolved_credentials = []
    ctx.request_policy.persisted_workflow_credential_ids = {"cred_1"}
    ctx.stream.send = AsyncMock(side_effect=_answer_each_card(cache, [("connected", "cred_1")]))

    update = await _call_ask_tool(ctx, credential_id="cred_1", rejected_by_site=True)

    assert update["status"] == "updated"
    assert "next" not in update and update["detail"].endswith(CREDENTIAL_BINDING_FACTS["saved_workflow"])
    assert [card.reason for card in _sent_cards(ctx)] == ["credential_rejected_by_site"]


_UPDATE_ASK_FORBIDDEN = ("do not ask again", "keep it as the workflow's credential", "keeps its saved sign-in")


def _update_ask_binding_setup(policy: RequestPolicy, credential: Credential, binding_case: str) -> None:
    login_url = "https://portal.example.com/login"
    if binding_case == "saved_workflow":
        policy.persisted_workflow_credential_ids = ["cred_1"]
        policy.auto_bound_credentials = [credential]
        policy.live_page_admitted_urls = {"cred_1": login_url}
        return
    policy.resolved_credentials = [credential]
    policy.live_page_admitted_urls = {"cred_1": login_url}
    if binding_case in ("matched_by_saved_url", "named"):
        policy.auto_bound_credentials = [credential]
    if binding_case == "named":
        policy.current_turn_named_credential_ids = {"cred_1"}


@pytest.mark.usefixtures("card_clock")
@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("binding_case", "binding"),
    [
        ("saved_workflow", "saved_workflow"),
        ("matched_by_saved_url", "matched_by_saved_url"),
        ("named", "not_bound"),
        ("picked", "not_bound"),
    ],
)
@pytest.mark.parametrize(
    ("rejected_by_site", "answer", "expected_status", "expected_detail"),
    [
        (True, ("skip", None), "skipped", "authtest simple was not updated. {binding}"),
        (True, ("unanswered", None), "unanswered", "authtest simple was not updated. {binding}"),
        (False, ("skip", None), "skipped", "authtest simple was not updated. It still has no authenticator. {binding}"),
        (
            False,
            ("unanswered", None),
            "unanswered",
            "authtest simple was not updated. It still has no authenticator. {binding}",
        ),
        (
            False,
            ("connected", "cred_1"),
            "saved_without_authenticator",
            "authtest simple was saved but still has no authenticator. {binding}",
        ),
    ],
    ids=["rejected_skip", "rejected_timeout", "totp_skip", "totp_timeout", "totp_saved_without_authenticator"],
)
async def test_an_update_card_left_unchanged_reports_how_the_credential_is_bound(
    monkeypatch: pytest.MonkeyPatch,
    binding_case: str,
    binding: str,
    rejected_by_site: bool,
    answer: _CardAnswer,
    expected_status: str,
    expected_detail: str,
) -> None:
    cache = _FakeCache()
    ctx = _tool_ctx(monkeypatch, cache)
    ctx.browser_session_id = "pbs_debug"
    ctx.ember_config = EmberConfig(credential_pause_enabled=True, credential_pause_timeout_seconds=1)
    credential = wire_credential_vault(monkeypatch, PasswordCredential(username="u", password="p", totp=None))
    _update_ask_binding_setup(ctx.request_policy, credential, binding_case)
    ctx.stream.send = AsyncMock(side_effect=_answer_each_card(cache, [answer]))

    result = await _call_ask_tool(ctx, credential_id="cred_1", rejected_by_site=rejected_by_site)

    [card] = _sent_cards(ctx)
    assert (card.credential_binding, card.sign_in_browser_session_id) == (binding, "pbs_debug")
    assert result["status"] == expected_status
    assert result["detail"] == expected_detail.format(binding=CREDENTIAL_BINDING_FACTS[binding])
    serialized = json.dumps(result).lower()
    assert not any(phrase in serialized for phrase in _UPDATE_ASK_FORBIDDEN)
    assert (ctx.credential_pause_outcome, ctx.credential_pause_receipts) == (None, [])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("origin_arm", "binding"),
    [
        ("live_page_admitted", "matched_by_saved_url"),
        ("executed_credential_fill", "not_bound"),
        (None, "not_bound"),
    ],
)
async def test_an_update_card_on_a_carried_login_claims_a_url_match_only_when_a_page_matched_it(
    monkeypatch: pytest.MonkeyPatch,
    origin_arm: Literal["live_page_admitted", "executed_credential_fill"] | None,
    binding: str,
) -> None:
    cache = _FakeCache()
    ctx = _tool_ctx(monkeypatch, cache)
    ctx.browser_session_id = "pbs_debug"
    ctx.ember_config = EmberConfig(credential_pause_enabled=True, credential_pause_timeout_seconds=1)
    wire_credential_vault(monkeypatch, PasswordCredential(username="u", password="p", totp=None))
    earlier = StructuredContext(
        proposed_credential=ProposedCredential(
            credential_id="cred_1", admitted_url="https://portal.example.com/login", origin_arm=origin_arm
        )
    )
    await _seed_proposed_credential(
        ctx.request_policy, organization_id="org-1", global_llm_context=earlier.to_json_str()
    )
    ctx.stream.send = AsyncMock(side_effect=_answer_each_card(cache, [("skip", None)]))

    result = await _call_ask_tool(ctx, credential_id="cred_1", rejected_by_site=True)

    [card] = _sent_cards(ctx)
    assert card.credential_binding == binding
    assert result["detail"] == f"authtest simple was not updated. {CREDENTIAL_BINDING_FACTS[binding]}"


@pytest.mark.asyncio
async def test_a_registration_card_offers_no_sign_in_of_your_own(monkeypatch: pytest.MonkeyPatch) -> None:
    cache = _FakeCache()
    ctx = _tool_ctx(monkeypatch, cache)
    ctx.browser_session_id = "pbs_debug"
    ctx.client_supports_credential_generation = True
    _registration_database(monkeypatch, _make_credential("cred_new", "Portal test account"))
    ctx.stream.send = AsyncMock(side_effect=_answer_each_card(cache, [("skip", None)]))

    await _call_ask_tool(ctx, registration=_REGISTRATION)

    [card] = _sent_cards(ctx)
    assert card.registration is not None
    assert (card.sign_in_browser_session_id, card.credential_binding) == (None, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("rejected_by_site", [True, False])
async def test_signing_in_on_an_update_card_answers_the_turn_like_a_pick_card(
    monkeypatch: pytest.MonkeyPatch, rejected_by_site: bool
) -> None:
    cache = _FakeCache()
    ctx = _tool_ctx(monkeypatch, cache)
    ctx.browser_session_id = "pbs_debug"
    credential = wire_credential_vault(monkeypatch, PasswordCredential(username="u", password="p", totp=None))
    ctx.request_policy.resolved_credentials = [credential]
    ctx.latest_diagnosis_repair_contract = _repair_contract(
        RepairNextAction.ASK, DiagnosisFailureType.MISSING_CREDENTIAL_OR_INIT
    )
    ctx.stream.send = AsyncMock(side_effect=_answer_each_card(cache, [("signed_in", None)]))

    result = await _call_ask_tool(ctx, credential_id="cred_1", rejected_by_site=rejected_by_site)

    assert (result["status"], result["browser_profile_id"], result["credential_provided"]) == (
        "signed_in",
        "bp_signed_in",
        False,
    )
    assert result["detail"] == (
        f"{credential_pause_module.signed_in_facts(_SIGNED_IN_PORTAL)} authtest simple was not updated. "
        f"{CREDENTIAL_BINDING_FACTS['not_bound']}"
    )
    assert ctx.request_policy.credential_pause_signed_in_profile_id == "bp_signed_in"
    assert ctx.request_policy.resolved_credentials == [credential]
    assert ctx.credential_pause_outcome == "signed_in"
    assert [receipt["outcome"] for receipt in ctx.credential_pause_receipts] == ["signed_in"]
    assert ctx.credential_pause_receipts[0]["browserProfileId"] == "bp_signed_in"
    assert [resolved.outcome for resolved in _sent_resolutions(ctx)] == ["signed_in"]
    assert credential_pause_module.credential_pause_reason(ctx) == "missing_credential_run_failure"
    assert await maybe_credential_pause(ctx, _fake_result(), ctx.stream, ctx.ember_config) is None
    assert len(_sent_cards(ctx)) == 1


_TERMINAL_SENTINEL = "Sentinel-Pw-7731"


@pytest.mark.asyncio
async def test_the_finalize_seam_opens_the_card_on_a_redacted_secret_draft_for_the_user_origin_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = make_ember_context()
    ctx.organization_id = "org-1"
    ctx.turn_id = "turn-1"
    ctx.workflow_copilot_chat_id = "chat-1"
    ctx.client_supports_credential_pause = True
    ctx.browser_session_id = "pbs_debug"
    ctx.request_policy = _redacted_secret_policy(f"https://portal.example.com/login?p={_TERMINAL_SENTINEL}")
    ctx.request_policy.login_page_urls = [f"https://portal.example.com/login/{_TERMINAL_SENTINEL}?next=/billing"]
    ctx.latest_diagnosis_repair_contract = make_missing_credential_ask_contract()
    cache = _answered_cache("connected", "cred_1")
    monkeypatch.setattr(credential_pause_module.app._inst, "CACHE", cache, raising=False)
    _stub_credential_lookup(monkeypatch, _make_credential())
    stream = _make_stream()

    resume = await maybe_credential_pause(
        ctx, _fake_result(), stream, EmberConfig(credential_pause_enabled=True, credential_pause_timeout_seconds=5)
    )

    assert resume is not None
    [card] = [
        call.args[0]
        for call in stream.send.await_args_list
        if call.args[0].type == EmberStreamMessageType.CREDENTIAL_REQUIRED
    ]
    record = _decode_active_pause(
        next(
            value
            for key, value, _ in cache.set_calls
            if key == credential_pause_active_key("org-1", "chat-1", "turn-1")
        )
    )
    assert record is not None and record.manual_sign_in is not None
    assert card.login_page_urls == ["https://portal.example.com"]
    assert card.sign_in_browser_session_id == "pbs_debug"
    assert record.manual_sign_in.login_urls == ["https://portal.example.com"]
    assert ctx.request_policy.live_page_admitted_urls["cred_1"] == "https://portal.example.com"
    assert ctx.request_policy.allow_run_blocks is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("site_urls", "login_page_urls"),
    [
        (("https://portal.example.com/login",), ["https://elsewhere.example.net/login"]),
        ((), ["https://portal.example.com/login"]),
    ],
    ids=["classifier_url_off_the_user_site", "no_user_url"],
)
async def test_the_finalize_seam_opens_no_card_on_a_redacted_secret_draft_without_a_user_origin(
    monkeypatch: pytest.MonkeyPatch, site_urls: tuple[str, ...], login_page_urls: list[str]
) -> None:
    ctx = make_ember_context()
    ctx.organization_id = "org-1"
    ctx.turn_id = "turn-1"
    ctx.workflow_copilot_chat_id = "chat-1"
    ctx.client_supports_credential_pause = True
    ctx.request_policy = _redacted_secret_policy(*site_urls)
    ctx.request_policy.login_page_urls = login_page_urls
    ctx.latest_diagnosis_repair_contract = make_missing_credential_ask_contract()
    monkeypatch.setattr(
        credential_pause_module.app._inst, "CACHE", _answered_cache("connected", "cred_1"), raising=False
    )
    stream = _make_stream()

    resume = await maybe_credential_pause(
        ctx, _fake_result(), stream, EmberConfig(credential_pause_enabled=True, credential_pause_timeout_seconds=5)
    )

    assert resume is None
    stream.send.assert_not_awaited()
    assert ctx.request_policy.live_page_admitted_urls == {}


@pytest.mark.parametrize(
    ("user_url", "origin"),
    [
        (
            f"https://portal.example.com:8443/{_TERMINAL_SENTINEL}?p={_TERMINAL_SENTINEL}",
            "https://portal.example.com:8443",
        ),
        ("http://[::1]:8900/login", "http://[::1]:8900"),
        ("https://[2001:db8::1]/sign-in", "https://[2001:db8::1]"),
        ("www.portal.example.com/login", "https://www.portal.example.com"),
        (f"https://ops:{_TERMINAL_SENTINEL}@portal.example.com/login", ""),
    ],
    ids=["path_and_query", "ipv6_loopback_port", "ipv6", "schemeless", "userinfo"],
)
def test_the_raw_secret_card_sees_only_the_origin(user_url: str, origin: str) -> None:
    assert credential_pause_module.raw_secret_card_origin(user_url) == origin


_SIGNED_IN_SCOPE_PHRASES = ("this turn's tests only", "start signed out")


@pytest.mark.asyncio
async def test_a_run_derived_card_answered_by_signing_in_resumes_with_facts_and_does_not_fire_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = make_ember_context()
    ctx.organization_id = "org-1"
    ctx.turn_id = "turn-1"
    ctx.workflow_copilot_chat_id = "chat-1"
    ctx.client_supports_credential_pause = True
    ctx.latest_diagnosis_repair_contract = make_missing_credential_ask_contract()
    ctx.request_policy = RequestPolicy(login_page_urls=["https://portal.example.com/login"])
    signed_in = credential_pause_module.SignedInProfile(
        browser_profile_id="bp_signed_in",
        profile_name="Sign-in for portal.example.com",
        site="portal.example.com",
        cookie_count=2,
    )
    cache = _FakeCache()
    cache.store[credential_response_cache_key("org-1", "chat-1", "turn-1")] = encode_credential_response(
        "signed_in", None, "tok-1", signed_in=signed_in
    )
    monkeypatch.setattr(credential_pause_module.app._inst, "CACHE", cache, raising=False)
    monkeypatch.setattr(credential_pause_module, "CREDENTIAL_RESPONSE_POLL_SECONDS", 0.01)
    config = EmberConfig(credential_pause_enabled=True, credential_pause_timeout_seconds=5)

    resume_msgs = await maybe_credential_pause(ctx, _fake_result(), _make_stream(), config)

    assert resume_msgs is not None
    resume_text = json.dumps(resume_msgs)
    assert credential_pause_module.signed_in_facts(signed_in) in resume_text
    assert all(phrase in resume_text for phrase in _SIGNED_IN_SCOPE_PHRASES)
    assert ctx.credential_pause_outcome == "signed_in"
    assert _turn_credential_prompt_reason(ctx) is None
    assert await maybe_credential_pause(ctx, _fake_result(), _make_stream(), config) is None


@pytest.mark.asyncio
async def test_a_card_answered_by_signing_in_tells_the_tool_what_happened(monkeypatch: pytest.MonkeyPatch) -> None:
    signed_in = credential_pause_module.SignedInProfile(
        browser_profile_id="bp_signed_in",
        profile_name="Sign-in for portal.example.com",
        site="portal.example.com",
        cookie_count=2,
    )
    cache = _FakeCache()
    cache.store[credential_response_cache_key("org-1", "chat-1", "turn-1")] = encode_credential_response(
        "signed_in", None, "tok-1", signed_in=signed_in
    )
    ctx = _tool_ctx(monkeypatch, cache)

    result = await _call_ask_tool(ctx)

    assert (result["status"], result["browser_profile_id"]) == ("signed_in", "bp_signed_in")
    assert all(phrase in result["detail"] for phrase in _SIGNED_IN_SCOPE_PHRASES)


_REGISTRATION = {
    "username": "tester@example.com",
    "credential_name": "Portal test account",
    "password_length": 24,
    "charset": "alphanumeric_symbols",
}


@pytest.mark.parametrize(
    ("length", "charset", "classes"),
    [
        (24, "alphanumeric_symbols", 4),
        (128, "alphanumeric_symbols", 4),
        (24, "alphanumeric", 3),
        (128, "alphanumeric", 3),
    ],
)
def test_registration_password_has_the_length_and_every_class_of_its_charset(
    length: int, charset: Literal["alphanumeric", "alphanumeric_symbols"], classes: int
) -> None:
    for _ in range(50):
        password = generate_registration_password(length, charset)
        present = [
            any(c.islower() for c in password),
            any(c.isupper() for c in password),
            any(c.isdigit() for c in password),
            any(c in SAFE_SYMBOLS for c in password),
        ]
        assert len(password) == length
        assert sum(present) == classes
        assert all(c.isalnum() or c in SAFE_SYMBOLS for c in password)


@pytest.mark.parametrize("length", [23, 129])
def test_registration_password_refuses_a_length_outside_its_bounds(length: int) -> None:
    with pytest.raises(ValueError):
        generate_registration_password(length, "alphanumeric")


class _RegistrationVault:
    """Stands in for the shared create path: records what it was asked to store and can fail or stall."""

    def __init__(
        self,
        credential: Credential,
        *,
        reject: bool = False,
        fail: bool = False,
        delay: float = 0.0,
        stored_password: str | None = None,
        read_delay: float = 0.0,
        read_fails: bool = False,
        vault_status: int | None = None,
        prepare_delay: float = 0.0,
    ):
        self.credential = credential
        self.prepare_delay = prepare_delay
        self.vault_status = vault_status
        self.reject = reject
        self.fail = fail
        self.delay = delay
        self.stored_password = stored_password
        self.read_delay = read_delay
        self.read_fails = read_fails
        self.prepared = 0
        self.passwords: list[str] = []
        self.stored = 0
        self.hooks_run: list[str] = []

    async def prepare(self, organization_id: str, data: CreateCredentialRequest) -> _RegistrationVault:
        self.prepared += 1
        await asyncio.sleep(self.prepare_delay)
        if self.reject:
            raise HTTPException(status_code=400, detail="No credential vault is configured")
        return self

    async def store(
        self,
        organization_id: str,
        data: CreateCredentialRequest,
        created_by: str | None,
        service: _RegistrationVault,
        tasks: BackgroundTasks,
    ) -> Credential:
        self.passwords.append(data.credential.password)
        await asyncio.sleep(self.delay)
        if self.fail:
            try:
                raise RuntimeError(f"vault rejected password '{data.credential.password}'")
            except RuntimeError:
                logging.getLogger("skyvern.test.vault").exception("vault create failed")
            raise HTTPException(status_code=502, detail=f"Custom credential service returned HTTP 500 for {data.name}")
        self.stored += 1
        tasks.add_task(self._run_hook, self.credential.credential_id)
        return self.credential

    # Starlette sends a sync task to a worker thread, so a sync append lands whenever that thread runs.
    async def _run_hook(self, credential_id: str) -> None:
        self.hooks_run.append(credential_id)

    async def create_credential(
        self, organization_id: str, data: CreateCredentialRequest, created_by: str | None
    ) -> Credential:
        self.passwords.append(data.credential.password)
        assert self.vault_status is not None
        raise VaultHttpException(self.vault_status, "https://vault.example.test/credentials")

    async def get_credential_item(self, db_credential: Credential) -> CredentialItem:
        await asyncio.sleep(self.read_delay)
        password = self.stored_password or self.passwords[-1]
        if self.read_fails:
            raise RuntimeError(f"vault read returned password '{password}' in an unexpected shape")
        return CredentialItem(
            item_id=db_credential.item_id,
            name=db_credential.name,
            credential_type=CredentialType.PASSWORD,
            credential=PasswordCredential(username="tester@example.com", password=password),
        )

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(ember_routes, "prepare_credential_create", self.prepare)
        if self.vault_status is None:
            monkeypatch.setattr(ember_routes, "store_new_credential", self.store)


def _registration_database(
    monkeypatch: pytest.MonkeyPatch, credential: Credential, readback: list[Credential] | None = None
) -> SimpleNamespace:
    database = SimpleNamespace(
        credentials=SimpleNamespace(
            get_credentials_by_ids=AsyncMock(return_value=[credential]),
            get_credentials=AsyncMock(return_value=readback or []),
        ),
        workflow_params=SimpleNamespace(record_pending_ember_turn_credential_resume=AsyncMock()),
    )
    monkeypatch.setattr(credential_pause_module.app, "DATABASE", database)
    return database


def _seed_registration_pause(
    cache: _FakeCache, *, expires_at: datetime | None = None, registration: bool = True
) -> None:
    cache.store[credential_pause_active_key("org-1", "chat-1", "turn-1")] = _encode_active_pause(
        "tok-1",
        expires_at or datetime.now(timezone.utc) + timedelta(minutes=5),
        registration=EmberCredentialRegistration(**_REGISTRATION) if registration else None,
    )


async def _generate(*, resume_token: str = "tok-1", organization_id: str = "org-1") -> EmberCredentialGenerateResult:
    with skyvern_context.scoped(SkyvernContext()):
        return await ember_credential_generate(
            EmberCredentialGenerateRequest(
                turn_id="turn-1", workflow_copilot_chat_id="chat-1", resume_token=resume_token
            ),
            organization=SimpleNamespace(organization_id=organization_id),  # type: ignore[arg-type]
            current_user_id="user-1",
        )


def _registration_record(cache: _FakeCache) -> EmberCredentialRegistration | None:
    record = _decode_active_pause(cache.store[credential_pause_active_key("org-1", "chat-1", "turn-1")])
    assert record is not None and record.status == "pending"
    return record.registration


@pytest.mark.asyncio
async def test_registration_card_generates_one_credential_and_resumes_with_only_its_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = _FakeCache()
    ctx = _tool_ctx(monkeypatch, cache)
    ctx.client_supports_credential_generation = True
    credential = _make_credential("cred_new", "Portal test account")
    database = _registration_database(monkeypatch, credential)
    vault = _RegistrationVault(credential)
    vault.install(monkeypatch)
    responses: list[EmberCredentialGenerateResult] = []

    async def answer_with_generate(
        frame: EmberCredentialRequiredUpdate | EmberCredentialPauseResolvedUpdate,
    ) -> bool:
        if frame.type == EmberStreamMessageType.CREDENTIAL_REQUIRED:
            responses.append(await _generate(resume_token=frame.resume_token))
        return True

    ctx.stream.send.side_effect = answer_with_generate
    with capture_logs() as logs:
        result = await _call_ask_tool(ctx, registration=_REGISTRATION)

    [card] = _sent_cards(ctx)
    assert card.reason == "credential_registration"
    assert card.login_page_urls == ["https://portal.example.com/login"]
    assert card.registration is not None
    assert (card.registration.username, card.registration.credential_name) == (
        "tester@example.com",
        "Portal test account",
    )
    assert [response.result for response in responses] == ["connected"]
    assert result["status"] == "connected"
    assert result["credential_id"] == "cred_new"
    assert (result["generated"], result["site_effect"]) == (True, "none")
    assert "next" not in result and "data" not in result
    assert ctx.request_policy.live_page_admitted_urls == {"cred_new": "https://portal.example.com/login"}
    ctx.block_authoring_policy = BlockAuthoringPolicy.CODE_ONLY_BROWSER
    grant, error = await tools_module.credential_fill._credential_fill_origin_grant(ctx, "cred_new")
    assert error is None and grant is not None
    assert tools_module.credential_fill._within_grant("https://portal.example.com/signup", grant)
    assert not tools_module.credential_fill._within_grant("https://sso.example.com/signup", grant)
    assert not tools_module.credential_fill._within_grant("https://elsewhere.example.net/signup", grant)
    assert vault.stored == 1
    await asyncio.sleep(0)
    assert vault.hooks_run == ["cred_new"]
    database.workflow_params.record_pending_ember_turn_credential_resume.assert_awaited()
    [password] = vault.passwords
    surfaces = [
        json.dumps(result),
        *(call.args[0].model_dump_json() for call in ctx.stream.send.await_args_list),
        *(str(value) for value in cache.store.values()),
        *(response.model_dump_json() for response in responses),
        json.dumps(logs, default=str),
    ]
    assert all(password not in surface for surface in surfaces)


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["generate", "pick"])
async def test_registration_card_during_origin_recovery_admits_its_generated_credential_without_site_evidence(
    monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    cache = _FakeCache()
    ctx = _recovery_ctx(monkeypatch, cache)
    ctx.client_supports_credential_generation = True
    generated = _make_credential("cred_new", "Portal test account")
    picked = _make_credential("cred_blank")
    database = _registration_database(monkeypatch, generated if answer == "generate" else picked)
    database.credentials.get_credential = AsyncMock(return_value=None)
    vault = _RegistrationVault(generated)
    vault.install(monkeypatch)

    async def answer_card(
        frame: EmberCredentialRequiredUpdate | EmberCredentialPauseResolvedUpdate,
    ) -> bool:
        if frame.type == EmberStreamMessageType.CREDENTIAL_REQUIRED:
            if answer == "generate":
                await _generate(resume_token=frame.resume_token)
            else:
                cache.store[credential_response_cache_key("org-1", "chat-1", "turn-1")] = encode_credential_response(
                    "connected", "cred_blank", frame.resume_token
                )
        return True

    ctx.stream.send.side_effect = answer_card
    result = await _call_ask_tool(ctx, login_page_url=f"{_IDP_ORIGIN}/login", registration=_REGISTRATION)

    [card] = _sent_cards(ctx)
    assert card.registration is not None
    if answer == "generate":
        assert (result["status"], result["credential_id"]) == ("connected", "cred_new")
        assert ctx.credential_pause_outcome == "connected"
        assert ctx.request_policy.live_page_admitted_urls["cred_new"] == f"{_IDP_ORIGIN}/login"
        assert ctx.credential_origin_recovery is None
    else:
        assert vault.passwords == []
        assert "cred_blank" not in ctx.request_policy.live_page_admitted_urls
        assert ctx.credential_pause_outcome == "not_admitted"
        _assert_declined(ctx, result, "connected_other_site")


@pytest.mark.asyncio
async def test_registration_ask_on_an_origin_recovery_handback_after_a_generate_raises_no_card(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = _FakeCache()
    ctx = _tool_ctx(monkeypatch, cache)
    ctx.client_supports_credential_generation = True
    generated = _make_credential("cred_new", "Portal test account")
    _registration_database(monkeypatch, generated)
    vault = _RegistrationVault(generated)
    vault.install(monkeypatch)

    async def answer_with_generate(
        frame: EmberCredentialRequiredUpdate | EmberCredentialPauseResolvedUpdate,
    ) -> bool:
        if frame.type == EmberStreamMessageType.CREDENTIAL_REQUIRED:
            await _generate(resume_token=frame.resume_token)
        return True

    ctx.stream.send.side_effect = answer_with_generate
    first = await _call_ask_tool(ctx, registration=_REGISTRATION)
    assert first["status"] == "connected"
    ctx.credential_origin_recovery = _PENDING

    handback = await _call_ask_tool(ctx, login_page_url=f"{_IDP_ORIGIN}/login", registration=_REGISTRATION)

    ctx.request_policy = _redacted_secret_policy("https://portal.example.com/login")
    redacted_reask = await _call_ask_tool(ctx, registration=_REGISTRATION)

    assert (handback["status"], redacted_reask["status"]) == ("already_generated", "already_generated")
    assert len(_sent_cards(ctx)) == 1
    assert (vault.stored, len(vault.passwords)) == (1, 1)
    assert ctx.credential_origin_recovery == _PENDING


@pytest.mark.asyncio
@pytest.mark.parametrize("reask", ["origin_recovery", "plain_card"])
@pytest.mark.parametrize("outcome", ["unknown", "rejected"])
async def test_registration_reask_after_an_unconfirmed_generate_never_creates_a_second_credential(
    monkeypatch: pytest.MonkeyPatch, outcome: str, reask: str
) -> None:
    cache = _FakeCache()
    ctx = _tool_ctx(monkeypatch, cache)
    ctx.client_supports_credential_generation = True
    _registration_database(monkeypatch, _make_credential("cred_new", "Portal test account"))
    vault = _RegistrationVault(
        _make_credential("cred_new", "Portal test account"), reject=outcome == "rejected", fail=outcome == "unknown"
    )
    vault.install(monkeypatch)
    generated: list[str] = []

    async def generate_then_skip(
        frame: EmberCredentialRequiredUpdate | EmberCredentialPauseResolvedUpdate,
    ) -> bool:
        if frame.type == EmberStreamMessageType.CREDENTIAL_REQUIRED:
            generated.append((await _generate(resume_token=frame.resume_token)).result)
            await resolve_credential_pause(
                cache,
                organization_id="org-1",
                workflow_copilot_chat_id="chat-1",
                turn_id=frame.turn_id,
                resume_token=frame.resume_token,
                action="skip",
                credential_id=None,
            )
        return True

    ctx.stream.send.side_effect = generate_then_skip
    first = await _call_ask_tool(ctx, registration=_REGISTRATION)
    assert (first["status"], generated) == ("skipped", [outcome])
    login_page_url = "https://portal.example.com/login"
    if reask == "origin_recovery":
        ctx.credential_origin_recovery = _PENDING
        login_page_url = f"{_IDP_ORIGIN}/login"

    second = await _call_ask_tool(ctx, login_page_url=login_page_url, registration=_REGISTRATION)

    if outcome == "unknown":
        assert second["status"] == "already_generated"
        assert len(_sent_cards(ctx)) == 1
        assert (vault.prepared, len(vault.passwords), generated) == (1, 1, ["unknown"])
    else:
        assert len(_sent_cards(ctx)) == 2
        assert (vault.prepared, vault.passwords, generated) == (2, [], ["rejected", "rejected"])


@pytest.mark.asyncio
async def test_registration_card_skipped_creates_no_credential_and_cannot_generate_afterwards(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = _FakeCache()
    ctx = _tool_ctx(monkeypatch, cache)
    ctx.client_supports_credential_generation = True
    _registration_database(monkeypatch, _make_credential())
    vault = _RegistrationVault(_make_credential())
    vault.install(monkeypatch)
    ctx.stream.send.side_effect = _answer_each_card(cache, [("skip", None)])

    result = await _call_ask_tool(ctx, registration=_REGISTRATION)

    assert result["status"] == "skipped"
    with pytest.raises(HTTPException) as late:
        await _generate()
    assert late.value.status_code == status.HTTP_409_CONFLICT
    assert (vault.prepared, vault.passwords) == (0, [])


@pytest.mark.asyncio
async def test_registration_card_answered_with_a_saved_login_does_not_report_it_generated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = _FakeCache()
    ctx = _tool_ctx(monkeypatch, cache)
    ctx.client_supports_credential_generation = True
    _registration_database(monkeypatch, _make_credential("cred_saved", "Saved login"))
    vault = _RegistrationVault(_make_credential())
    vault.install(monkeypatch)
    ctx.stream.send.side_effect = _answer_each_card(cache, [("connected", "cred_saved")])

    result = await _call_ask_tool(ctx, registration=_REGISTRATION)

    assert (result["status"], result["credential_id"]) == ("connected", "cred_saved")
    assert "generated" not in result and "site_effect" not in result
    assert (vault.prepared, vault.passwords) == (0, [])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ({"registration": {**_REGISTRATION, "password_length": 23}}, "unsupported_constraints"),
        ({"registration": {**_REGISTRATION, "password_length": 129}}, "unsupported_constraints"),
        ({"registration": {**_REGISTRATION, "username": " "}}, None),
        ({"registration": _REGISTRATION, "credential_id": "cred_1"}, None),
    ],
)
async def test_registration_ask_outside_the_typed_bounds_raises_no_card(
    monkeypatch: pytest.MonkeyPatch, arguments: dict[str, Any], expected: str | None
) -> None:
    ctx = _tool_ctx(monkeypatch)
    ctx.client_supports_credential_generation = True

    result = await _call_ask_tool(ctx, **arguments)

    assert (result["ok"], result.get("status")) == (expected is not None, expected)
    assert "fallback" not in result and "next" not in result
    assert _sent_cards(ctx) == []
    assert ctx.credential_pause_used is False


@pytest.mark.asyncio
@pytest.mark.parametrize("recovery_pending", [False, True])
async def test_registration_ask_is_unavailable_when_the_client_cannot_generate(
    monkeypatch: pytest.MonkeyPatch, recovery_pending: bool
) -> None:
    ctx = _recovery_ctx(monkeypatch, _FakeCache()) if recovery_pending else _tool_ctx(monkeypatch)
    ctx.client_supports_credential_generation = False
    origin = _IDP_ORIGIN if recovery_pending else "https://portal.example.com"

    result = await _call_ask_tool(ctx, login_page_url=f"{origin}/signup?plan=1", registration=_REGISTRATION)

    assert (result["ok"], result["status"]) == (True, "unavailable")
    assert "fallback" not in result and "next" not in result
    assert "secret" not in result["detail"]
    assert _sent_cards(ctx) == []
    assert ctx.credential_origin_recovery == (_PENDING if recovery_pending else None)
    assert ctx.credential_origin_refusals == set()


@pytest.mark.asyncio
async def test_a_generate_ask_on_a_redacted_turn_creates_nothing_and_the_ordinary_card_then_connects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Catches generation left on for a redacted turn, or its refusal using up the ordinary card."""
    cache = _FakeCache()
    ctx = _tool_ctx(monkeypatch, cache)
    ctx.client_supports_credential_generation = True
    ctx.request_policy = _redacted_secret_policy("https://portal.example.com/signup?invite=abc")
    saved = _make_credential("cred_saved", "Saved login")
    _registration_database(monkeypatch, saved)
    vault = _RegistrationVault(saved)
    vault.install(monkeypatch)
    ctx.stream.send.side_effect = _answer_each_card(cache, [("connected", "cred_saved")])
    signup_url = "https://portal.example.com/signup?invite=abc"

    refused = await _call_ask_tool(ctx, login_page_url=signup_url, registration=_REGISTRATION)

    assert (refused["ok"], refused["status"]) == (True, "unavailable")
    assert "registration" in refused["detail"] and "secret" in refused["detail"]
    assert "portal.example" not in str(refused)
    assert "fallback" not in refused and "next" not in refused
    assert _sent_cards(ctx) == []
    assert ctx.credential_pause_used is False
    assert ctx.request_policy.credential_ask_login_page_urls == []

    connected = await _call_ask_tool(ctx, login_page_url=signup_url)

    [card] = _sent_cards(ctx)
    assert (card.registration, card.login_page_urls) == (None, ["https://portal.example.com"])
    assert (connected["status"], connected["credential_id"]) == ("connected", "cred_saved")
    assert (vault.prepared, vault.stored, vault.passwords) == (0, 0, [])


def _readback_credential(credential_id: str, **update: Any) -> Credential:
    return _make_credential(credential_id, "Portal test account").model_copy(
        update={
            "username": "tester@example.com",
            "created_by": "user-1",
            "created_at": datetime.now(timezone.utc) + timedelta(seconds=5),
            **update,
        }
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["rejected", "slow_prepare", "vault_error", "timeout"])
async def test_registration_generate_failure_with_no_readback_match_reopens_the_card_once(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    cache = _FakeCache()
    monkeypatch.setattr(app._inst, "CACHE", cache, raising=False)
    _seed_registration_pause(cache)
    late = _readback_credential("cred_late")
    stale = _readback_credential("cred_stale", created_at=datetime.now(timezone.utc) - timedelta(hours=1))
    other_user = _readback_credential("cred_other", created_by="user-2")
    database = _registration_database(monkeypatch, late, readback=[other_user, stale])
    vault = _RegistrationVault(
        late,
        reject=failure == "rejected",
        fail=failure == "vault_error",
        delay=0.2 if failure == "timeout" else 0,
        prepare_delay=5 if failure == "slow_prepare" else 0,
    )
    vault.install(monkeypatch)
    monkeypatch.setattr(credential_pause_module, "MANUAL_SIGN_IN_CLAIM_SECONDS", 1)
    monkeypatch.setattr(ember_routes, "_CLAIM_FINISH_MARGIN_SECONDS", 0.5)
    monkeypatch.setattr(ember_routes, "_READBACK_RESERVE_SECONDS", 0.5)

    with capture_logs() as logs:
        started = time.monotonic()
        result = await _generate()
        assert time.monotonic() - started < 2
        expected = "rejected" if failure in ("rejected", "slow_prepare") else "unknown"
        assert result.result == expected
        assert result.credential_id is None
        if expected == "rejected":
            database.credentials.get_credentials.assert_not_awaited()
        registration = _registration_record(cache)
        assert registration is not None
        assert (registration.attempted, registration.outcome) == (True, expected)
        assert credential_response_cache_key("org-1", "chat-1", "turn-1") not in cache.store
        database.workflow_params.record_pending_ember_turn_credential_resume.assert_not_awaited()
        with pytest.raises(HTTPException) as again:
            await _generate()
        assert again.value.status_code == status.HTTP_409_CONFLICT
        assert len(vault.passwords) == (0 if expected == "rejected" else 1)
        await asyncio.sleep(0.3)
    assert vault.stored == (1 if failure == "timeout" else 0)
    assert vault.hooks_run == (["cred_late"] if failure == "timeout" else [])
    late_creates = [log["credential_id"] for log in logs if log["event"] == "ember_credential_generation_late_create"]
    assert late_creates == (["cred_late"] if failure == "timeout" else [])
    for password in vault.passwords:
        assert password not in json.dumps(logs, default=str)
        assert password not in result.model_dump_json()
        assert password not in str(cache.store)


@pytest.mark.asyncio
@pytest.mark.parametrize(("create_seconds", "expected_id"), [(0.2, "cred_new"), (1.5, None)])
async def test_registration_slow_create_connects_only_when_it_lands_before_the_wait_cutoff(
    monkeypatch: pytest.MonkeyPatch, create_seconds: float, expected_id: str | None
) -> None:
    cache = _FakeCache()
    monkeypatch.setattr(app._inst, "CACHE", cache, raising=False)
    monkeypatch.setattr(credential_pause_module, "MANUAL_SIGN_IN_CLAIM_SECONDS", 2)
    monkeypatch.setattr(ember_routes, "_CLAIM_FINISH_MARGIN_SECONDS", 0.5)
    monkeypatch.setattr(ember_routes, "_READBACK_RESERVE_SECONDS", 0.5)
    _seed_registration_pause(cache)
    credential = _make_credential("cred_new", "Portal test account")
    database = _registration_database(monkeypatch, credential)
    vault = _RegistrationVault(credential, delay=create_seconds)
    vault.install(monkeypatch)

    result = await _generate()
    with pytest.raises(HTTPException) as again:
        await _generate()

    assert again.value.status_code == status.HTTP_409_CONFLICT
    assert len(vault.passwords) == 1
    if expected_id is not None:
        assert (result.result, result.credential_id) == ("connected", expected_id)
        database.credentials.get_credentials.assert_not_awaited()
    else:
        assert (result.result, result.credential_id) == ("unknown", None)
        database.credentials.get_credentials.assert_awaited_once()
        registration = _registration_record(cache)
        assert registration is not None and registration.outcome == "unknown"
    await asyncio.sleep(create_seconds)
    assert vault.stored == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("vault_status", "expected"), [(422, "rejected"), (500, "unknown")])
async def test_registration_vault_refusal_is_rejected_only_for_a_4xx(
    monkeypatch: pytest.MonkeyPatch, vault_status: int, expected: str
) -> None:
    cache = _FakeCache()
    monkeypatch.setattr(app._inst, "CACHE", cache, raising=False)
    _seed_registration_pause(cache)
    credential = _readback_credential("cred_unrelated", created_by="user-2")
    database = _registration_database(monkeypatch, credential, readback=[credential])
    vault = _RegistrationVault(credential, vault_status=vault_status)
    vault.install(monkeypatch)

    with capture_logs() as logs:
        result = await _generate()
        with pytest.raises(HTTPException) as again:
            await _generate()

    assert (result.result, result.credential_id) == (expected, None)
    assert again.value.status_code == status.HTTP_409_CONFLICT
    assert len(vault.passwords) == 1
    if expected == "rejected":
        database.credentials.get_credentials.assert_not_awaited()
    else:
        database.credentials.get_credentials.assert_awaited()
    registration = _registration_record(cache)
    assert registration is not None and registration.outcome == expected
    password = vault.passwords[0]
    assert password not in json.dumps(logs, default=str)
    assert password not in result.model_dump_json()
    assert password not in str(cache.store)


@pytest.mark.asyncio
@pytest.mark.parametrize("readback", ["one", "two", "full_page", "other_password", "slow_read"])
async def test_registration_unknown_save_connects_only_a_single_readback_match(
    monkeypatch: pytest.MonkeyPatch, readback: str
) -> None:
    cache = _FakeCache()
    monkeypatch.setattr(app._inst, "CACHE", cache, raising=False)
    monkeypatch.setattr(credential_pause_module, "MANUAL_SIGN_IN_CLAIM_SECONDS", 1)
    monkeypatch.setattr(ember_routes, "_CLAIM_FINISH_MARGIN_SECONDS", 0.5)
    _seed_registration_pause(cache)
    match = _readback_credential("cred_match")
    rows = {
        "two": [match, _readback_credential("cred_twin")],
        "full_page": [match, *(_readback_credential(f"cred_{i}", username=f"u{i}@example.com") for i in range(99))],
    }.get(readback, [match])
    database = _registration_database(monkeypatch, match, readback=rows)
    vault = _RegistrationVault(
        match,
        fail=True,
        stored_password="Another-create's-password-1" if readback == "other_password" else None,
        read_delay=30 if readback == "slow_read" else 0,
    )
    vault.install(monkeypatch)

    started = time.monotonic()
    result = await _generate()

    assert time.monotonic() - started < 5

    assert len(vault.passwords) == 1
    with pytest.raises(HTTPException) as again:
        await _generate()
    assert again.value.status_code == status.HTTP_409_CONFLICT
    assert len(vault.passwords) == 1
    if readback == "one":
        assert (result.result, result.credential_id) == ("connected", "cred_match")
        response = json.loads(cache.store[credential_response_cache_key("org-1", "chat-1", "turn-1")])
        assert (response["action"], response["credential_id"]) == ("connected", "cred_match")
        database.workflow_params.record_pending_ember_turn_credential_resume.assert_awaited()
    else:
        assert (result.result, result.credential_id) == ("unknown", None)
        assert credential_response_cache_key("org-1", "chat-1", "turn-1") not in cache.store
        registration = _registration_record(cache)
        assert registration is not None and registration.outcome == "unknown"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "expected_status"),
    [
        ("bad_token", status.HTTP_403_FORBIDDEN),
        ("expired", status.HTTP_410_GONE),
        ("consumed", status.HTTP_409_CONFLICT),
        ("other_org", status.HTTP_404_NOT_FOUND),
        ("not_a_registration_card", status.HTTP_409_CONFLICT),
    ],
)
async def test_registration_generate_refuses_before_any_vault_call(
    monkeypatch: pytest.MonkeyPatch, case: str, expected_status: int
) -> None:
    cache = _FakeCache()
    monkeypatch.setattr(app._inst, "CACHE", cache, raising=False)
    _seed_registration_pause(
        cache,
        expires_at=datetime.now(timezone.utc) - timedelta(seconds=1) if case == "expired" else None,
        registration=case != "not_a_registration_card",
    )
    if case == "consumed":
        await resolve_credential_pause(
            cache,
            organization_id="org-1",
            workflow_copilot_chat_id="chat-1",
            turn_id="turn-1",
            resume_token="tok-1",
            action="skip",
            credential_id=None,
        )
    _registration_database(monkeypatch, _make_credential())
    vault = _RegistrationVault(_make_credential())
    vault.install(monkeypatch)

    with pytest.raises(HTTPException) as refused:
        await _generate(
            resume_token="tok-wrong" if case == "bad_token" else "tok-1",
            organization_id="org-2" if case == "other_org" else "org-1",
        )

    assert refused.value.status_code == expected_status
    assert (vault.prepared, vault.passwords) == (0, [])


@pytest.mark.asyncio
async def test_registration_created_after_the_pause_ended_is_reported_but_not_connected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = _FakeCache()
    monkeypatch.setattr(app._inst, "CACHE", cache, raising=False)
    _seed_registration_pause(cache)
    created = _make_credential("cred_late", "Portal test account")
    _registration_database(monkeypatch, created)
    vault = _RegistrationVault(created)
    vault.install(monkeypatch)
    store = vault.store

    async def store_while_the_waiter_gives_up(
        organization_id: str,
        data: CreateCredentialRequest,
        created_by: str | None,
        service: str,
        tasks: BackgroundTasks,
    ) -> Credential:
        cache.store[credential_pause_active_key("org-1", "chat-1", "turn-1")] = _encode_active_pause(
            "tok-1", datetime.now(timezone.utc), consumed=True
        )
        return await store(organization_id, data, created_by, service, tasks)

    monkeypatch.setattr(ember_routes, "store_new_credential", store_while_the_waiter_gives_up)

    result = await _generate()

    assert result.result == "created_not_connected"
    assert result.credential_id == "cred_late"
    assert credential_response_cache_key("org-1", "chat-1", "turn-1") not in cache.store


@pytest.mark.asyncio
async def test_registration_created_but_unrecorded_on_the_pause_is_reported_with_its_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cache = _FakeCache()
    monkeypatch.setattr(app._inst, "CACHE", cache, raising=False)
    _seed_registration_pause(cache)
    created = _make_credential("cred_saved", "Portal test account")
    _registration_database(monkeypatch, created)
    vault = _RegistrationVault(created)
    vault.install(monkeypatch)
    response_key = credential_response_cache_key("org-1", "chat-1", "turn-1")
    cache_set = cache.set

    async def set_failing_on_the_response(key: str, value: Any, ex: Any = None) -> None:
        if key == response_key:
            raise ConnectionError("cache unavailable")
        await cache_set(key, value, ex)

    monkeypatch.setattr(cache, "set", set_failing_on_the_response)

    result = await _generate()

    assert (result.result, result.credential_id) == ("created_not_connected", "cred_saved")
    assert len(vault.passwords) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["rejected", "vault_error"])
async def test_registration_card_reopened_after_its_deadline_passed_mid_save_is_still_answerable(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    cache = _FakeCache()
    monkeypatch.setattr(app._inst, "CACHE", cache, raising=False)
    _seed_registration_pause(cache)
    _registration_database(monkeypatch, _make_credential())
    vault = _RegistrationVault(_make_credential(), reject=failure == "rejected", fail=failure == "vault_error")
    vault.install(monkeypatch)
    active_key = credential_pause_active_key("org-1", "chat-1", "turn-1")
    prepare = vault.prepare

    async def prepare_once_the_deadline_has_passed(
        organization_id: str, data: CreateCredentialRequest
    ) -> _RegistrationVault:
        record = _decode_active_pause(cache.store[active_key])
        assert record is not None and record.status == "resolving"
        lapsed = replace(record, expires_at=datetime.now(timezone.utc) - timedelta(seconds=1))
        cache.store[active_key] = _encode_record(lapsed)
        return await prepare(organization_id, data)

    monkeypatch.setattr(ember_routes, "prepare_credential_create", prepare_once_the_deadline_has_passed)

    result = await _generate()

    record = _decode_active_pause(cache.store[active_key])
    assert record is not None and record.status == "pending"
    assert result.expires_at == record.expires_at
    assert record.expires_at > datetime.now(timezone.utc) + timedelta(
        seconds=settings.EMBER_CREDENTIAL_PAUSE_TIMEOUT_SECONDS - 5
    )
    await resolve_credential_pause(
        cache,
        organization_id="org-1",
        workflow_copilot_chat_id="chat-1",
        turn_id="turn-1",
        resume_token="tok-1",
        action="skip",
        credential_id=None,
    )
    assert credential_response_cache_key("org-1", "chat-1", "turn-1") in cache.store


@pytest.mark.asyncio
async def test_registration_ask_with_a_charset_outside_the_enum_returns_an_error_the_model_sees(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _tool_ctx(monkeypatch)
    ctx.client_supports_credential_generation = True
    arguments = json.dumps(
        {
            "login_page_url": "https://portal.example.com/login",
            "reason": "Needs 2FA.",
            "registration": {**_REGISTRATION, "charset": "letters_and_spaces"},
        }
    )

    result = json.loads(
        await tools_module.request_credential_tool.on_invoke_tool(
            ToolContext(context=ctx, tool_name="request_credential", tool_call_id="call-ask", tool_arguments=arguments),
            arguments,
        )
    )

    assert result["ok"] is False
    assert "registration.charset" in result["error"]
    assert _sent_cards(ctx) == []
    assert ctx.credential_pause_used is False


@pytest.fixture(params=[True, False], ids=["json", "console"])
def rendered_logs(monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest) -> Iterator[io.StringIO]:
    monkeypatch.setattr(settings, "JSON_LOGGING", request.param)
    root = logging.getLogger()
    saved_config = structlog.get_config()
    saved_handlers, saved_level = root.handlers[:], root.level
    stream = io.StringIO()
    try:
        setup_logger()
        handler = root.handlers[0]
        assert isinstance(handler, logging.StreamHandler)
        handler.setStream(stream)
        yield stream
    finally:
        structlog.configure(**saved_config)
        root.handlers[:] = saved_handlers
        root.setLevel(saved_level)


@pytest.mark.asyncio
async def test_registration_password_quoted_by_a_vault_error_is_scrubbed_from_rendered_logs_and_tracebacks(
    monkeypatch: pytest.MonkeyPatch, rendered_logs: io.StringIO
) -> None:
    cache = _FakeCache()
    monkeypatch.setattr(app._inst, "CACHE", cache, raising=False)
    _seed_registration_pause(cache)
    match = _readback_credential("cred_match")
    _registration_database(monkeypatch, match, readback=[match])
    vault = _RegistrationVault(match, fail=True, read_fails=True)
    vault.install(monkeypatch)

    result = await _generate()

    [password] = vault.passwords
    rendered = rendered_logs.getvalue()
    assert result.result == "unknown"
    assert "vault create failed" in rendered
    assert "ember_credential_generation_readback_failed" in rendered
    assert "in an unexpected shape" in rendered
    assert "Traceback" in rendered
    assert password not in rendered


@pytest.mark.usefixtures("card_clock")
@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["skip", "timeout"])
async def test_registration_card_reopened_after_an_unconfirmed_save_reports_it_when_skipped_or_unanswered(
    monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    cache = _FakeCache()
    ctx = _tool_ctx(monkeypatch, cache)
    ctx.client_supports_credential_generation = True
    ctx.ember_config = EmberConfig(credential_pause_enabled=True, credential_pause_timeout_seconds=1)
    monkeypatch.setattr(settings, "EMBER_CREDENTIAL_PAUSE_TIMEOUT_SECONDS", 1)
    _registration_database(monkeypatch, _make_credential())
    vault = _RegistrationVault(_make_credential(), fail=True)
    vault.install(monkeypatch)

    async def generate_then_answer(
        frame: EmberCredentialRequiredUpdate | EmberCredentialPauseResolvedUpdate,
    ) -> bool:
        if frame.type != EmberStreamMessageType.CREDENTIAL_REQUIRED:
            return True
        assert (await _generate(resume_token=frame.resume_token)).result == "unknown"
        if answer == "skip":
            await resolve_credential_pause(
                cache,
                organization_id="org-1",
                workflow_copilot_chat_id="chat-1",
                turn_id="turn-1",
                resume_token=frame.resume_token,
                action="skip",
                credential_id=None,
            )
        return True

    ctx.stream.send.side_effect = generate_then_answer
    result = await _call_ask_tool(ctx, registration=_REGISTRATION)

    assert result["status"] == ("skipped" if answer == "skip" else "unanswered")
    assert result["registration_outcome"] == "unknown"
    assert "next" not in result
    assert len(vault.passwords) == 1
    assert vault.passwords[0] not in json.dumps(result)


@pytest.mark.usefixtures("card_clock")
@pytest.mark.asyncio
async def test_registration_card_that_ran_out_mid_create_reports_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    cache = _FakeCache()
    ctx = _tool_ctx(monkeypatch, cache)
    ctx.client_supports_credential_generation = True
    ctx.ember_config = EmberConfig(credential_pause_enabled=True, credential_pause_timeout_seconds=1)
    monkeypatch.setattr(settings, "EMBER_CREDENTIAL_PAUSE_TIMEOUT_SECONDS", 1)
    monkeypatch.setattr(credential_pause_module, "MANUAL_SIGN_IN_CLAIM_SECONDS", 1)

    async def claim_and_abandon(
        frame: EmberCredentialRequiredUpdate | EmberCredentialPauseResolvedUpdate,
    ) -> bool:
        if frame.type == EmberStreamMessageType.CREDENTIAL_REQUIRED:
            await claim_credential_generation(
                cache,
                organization_id="org-1",
                workflow_copilot_chat_id="chat-1",
                turn_id="turn-1",
                resume_token=frame.resume_token,
            )
        return True

    ctx.stream.send.side_effect = claim_and_abandon
    result = await _call_ask_tool(ctx, registration=_REGISTRATION)

    assert result["status"] == "unanswered"
    assert result["registration_outcome"] == "unknown"


@pytest.mark.asyncio
async def test_registration_outcome_from_an_earlier_ask_is_not_reported_on_the_next(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = _tool_ctx(monkeypatch, _FakeCache())
    ctx.client_supports_credential_generation = True
    ctx.credential_registration_outcome = "rejected"
    ctx.client_supports_credential_pause_recovery = False
    ctx.stream.is_disconnected.return_value = True

    result = await _call_ask_tool(ctx, registration=_REGISTRATION)

    assert result["status"] == "unanswered"
    assert "registration_outcome" not in result


_SITE_A = "https://portal.example.com/login"
_SITE_B_ORIGIN = "https://account.example.org"
_SITE_B_ASK = f"{_SITE_B_ORIGIN}/login?next=%2Fhome#step-2"


class _CredentialRows:
    """The credentials table as the card's site write reaches it, with the repository's compare-and-set."""

    def __init__(self, *credentials: Credential) -> None:
        self.rows = {credential.credential_id: credential for credential in credentials}
        self.updates: list[dict[str, str | list[str]]] = []
        self.fail_after_write = False

    async def get_credentials_by_ids(self, ids: list[str], **_: object) -> list[Credential]:
        return [self.rows[credential_id] for credential_id in ids if credential_id in self.rows]

    async def get_credential(self, credential_id: str, organization_id: str | None = None) -> Credential | None:
        return self.rows.get(credential_id)

    async def update_credential(
        self,
        credential_id: str,
        organization_id: str,
        *,
        expected_site_urls: list[str] | None = None,
        tested_url: str | None = None,
        extra_site_urls: list[str] | None = None,
    ) -> Credential:
        row = self.rows[credential_id]
        if expected_site_urls is not None and expected_site_urls != saved_site_urls(
            row.tested_url, row.extra_site_urls
        ):
            raise CredentialSitesChangedError(credential_id)
        update: dict[str, str | list[str]] = {}
        if tested_url is not None:
            update["tested_url"] = tested_url
        if extra_site_urls is not None:
            update["extra_site_urls"] = extra_site_urls
        self.rows[credential_id] = row.model_copy(update=update)
        self.updates.append(update)
        if self.fail_after_write:
            raise RuntimeError("connection reset after commit")
        return self.rows[credential_id]


def _site_a_login(credential_id: str = "cred_svc", **update: object) -> Credential:
    return _make_credential(credential_id, "Service Login").model_copy(update={"tested_url": _SITE_A, **update})


def _site_question_ctx(
    monkeypatch: pytest.MonkeyPatch, rows: _CredentialRows, *, recovery: bool = True
) -> tuple[EmberContext, _FakeCache]:
    cache = _FakeCache()
    ctx = _recovery_ctx(monkeypatch, cache) if recovery else _tool_ctx(monkeypatch, cache)
    if recovery:
        ctx.credential_origin_recovery = CredentialOriginRecovery(
            _SITE_B_ORIGIN, "pending", refused_credential_id="cred_svc"
        )
    ctx.request_policy.resolved_credentials.append(rows.rows["cred_svc"])
    monkeypatch.setattr(
        app,
        "DATABASE",
        SimpleNamespace(
            credentials=rows,
            workflow_params=SimpleNamespace(record_pending_ember_turn_credential_resume=AsyncMock()),
        ),
    )
    vault_item = CredentialItem(
        item_id="item_1",
        name="Service Login",
        credential_type=CredentialType.PASSWORD,
        credential=PasswordCredential(username="user@example.com", password="synthetic-password"),
    )
    monkeypatch.setattr(
        app._inst,
        "CREDENTIAL_VAULT_SERVICES",
        {CredentialVaultType.SKYVERN: SimpleNamespace(get_credential_item=AsyncMock(return_value=vault_item))},
        raising=False,
    )
    monkeypatch.setattr(ember_routes, "get_request_principal", lambda: SimpleNamespace(organization_id="org-1"))
    monkeypatch.setattr(
        credential_pause_module, "get_request_principal", lambda: SimpleNamespace(organization_id="org-1")
    )
    ctx.block_authoring_policy = BlockAuthoringPolicy.CODE_ONLY_BROWSER
    return ctx, cache


async def _post_card_answer(
    frame: EmberCredentialRequiredUpdate,
    credential_id: str,
    site_answer: str | None = None,
    **extra: object,
) -> EmberCredentialResponseResult:
    return await ember_credential_response(
        EmberCredentialResponseRequest.model_validate(
            {
                "turn_id": frame.turn_id,
                "workflow_copilot_chat_id": frame.workflow_copilot_chat_id,
                "resume_token": frame.resume_token,
                "action": "connected",
                "credential_id": credential_id,
                "asks_site": True,
                "site_answer": site_answer,
                **extra,
            }
        ),
        organization=SimpleNamespace(organization_id="org-1"),  # type: ignore[arg-type]
    )


def _answer_site_question(
    answer: str | None, posted: list[EmberCredentialResponseResult], credential_id: str = "cred_svc"
) -> Callable[[EmberCredentialRequiredUpdate], Awaitable[bool]]:
    """Pick the login on the card through the route, then answer the site question it asks."""

    async def send(frame: EmberCredentialRequiredUpdate) -> bool:
        if frame.type != EmberStreamMessageType.CREDENTIAL_REQUIRED:
            return True
        # A site the client sends is ignored: the pause record holds the card's site.
        posted.append(await _post_card_answer(frame, credential_id, site="https://elsewhere.example.com/"))
        if answer is not None:
            posted.append(await _post_card_answer(frame, credential_id, answer))
        return True

    return send


@pytest.mark.asyncio
async def test_a_recovery_card_opens_with_the_site_question_for_the_refused_login(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = _CredentialRows(_site_a_login())
    ctx, _ = _site_question_ctx(monkeypatch, rows)
    posted: list[EmberCredentialResponseResult] = []

    async def answer_first_frame(frame: EmberCredentialRequiredUpdate) -> bool:
        if frame.type == EmberStreamMessageType.CREDENTIAL_REQUIRED:
            posted.append(await _post_card_answer(frame, "cred_svc", "add"))
        return True

    ctx.stream.send = AsyncMock(side_effect=answer_first_frame)

    result = await _ask(ctx, _SITE_B_ASK)

    [card] = _sent_cards(ctx)
    assert card.site_question is not None
    assert (card.site_question.credential_id, card.site_question.site) == ("cred_svc", _SITE_B_ORIGIN)
    assert card.site_question.saved_sites == ["https://portal.example.com"]
    assert [answer.result for answer in posted] == ["accepted"]
    assert rows.rows["cred_svc"].extra_site_urls == [f"{_SITE_B_ORIGIN}/login"]
    assert result["status"] == "connected"


def _page_on(monkeypatch: pytest.MonkeyPatch, url: str) -> None:
    monkeypatch.setattr(credential_fill_module, "_live_working_page_url", AsyncMock(return_value=url))
    monkeypatch.setattr(credential_pause_module, "live_working_page", AsyncMock(return_value=SimpleNamespace(url=url)))


@pytest.mark.asyncio
@pytest.mark.parametrize("rejected_by_site", [False, True])
@pytest.mark.parametrize("refusal", ["open_recovery", "refusals_only"])
async def test_an_update_ask_for_the_refused_login_opens_the_recovery_card_until_allow_saves_it_there(
    monkeypatch: pytest.MonkeyPatch, rejected_by_site: bool, refusal: str
) -> None:
    rows = _CredentialRows(_site_a_login())
    ctx, cache = _site_question_ctx(monkeypatch, rows)
    if refusal == "refusals_only":
        ctx.credential_origin_recovery = None
        ctx.credential_origin_refusals = {(_SITE_B_ORIGIN, "cred_svc")}
    posted: list[EmberCredentialResponseResult] = []
    ctx.stream.send = AsyncMock(side_effect=_answer_site_question("add", posted))

    result = await _request_credential(
        _SITE_B_ASK, "Add 2FA.", ctx, credential_id="cred_svc", rejected_by_site=rejected_by_site
    )

    [card] = _sent_cards(ctx)
    assert card.reason == "login_credentials_unresolved"
    assert card.credential_refs == []
    assert card.message == credential_fill_module._refused_login_recovery_card_text(_SITE_B_ORIGIN)
    assert posted[0].result == "site_question"
    assert result["status"] == "connected"
    assert "update_card" in result
    assert rows.rows["cred_svc"].extra_site_urls == [f"{_SITE_B_ORIGIN}/login"]
    assert ctx.credential_origin_recovery is None
    assert ctx.credential_origin_refusals == set()

    ctx.stream.send = AsyncMock(side_effect=_answer_each_card(cache, [("skip", None)]))
    await _request_credential(_SITE_B_ASK, "Add 2FA.", ctx, credential_id="cred_svc", rejected_by_site=rejected_by_site)

    [update_card] = _sent_cards(ctx)
    assert update_card.reason == ("credential_rejected_by_site" if rejected_by_site else "credential_missing_totp")
    assert update_card.credential_refs == ["cred_svc"]


@pytest.mark.asyncio
async def test_adding_the_recovery_site_keeps_the_first_and_later_turns_fill_on_each_saved_origin_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = _CredentialRows(_site_a_login())
    ctx, _ = _site_question_ctx(monkeypatch, rows)
    posted: list[EmberCredentialResponseResult] = []
    ctx.stream.send = AsyncMock(side_effect=_answer_site_question("add", posted))

    with capture_logs() as logs:
        result = await _ask(ctx, _SITE_B_ASK)

    asked, allowed = posted
    assert asked.result == "site_question"
    assert asked.site_question.site == _SITE_B_ORIGIN
    assert asked.site_question.saved_sites == ["https://portal.example.com"]
    assert asked.site_question.vault_sourced is False
    assert asked.site_question.name == "Service Login"
    assert allowed.result == "accepted"
    assert result["status"] == "connected"
    assert "saved_site_change" in result
    [resolved] = _sent_resolutions(ctx)
    assert (resolved.outcome, resolved.site_answer, resolved.site_a, resolved.site_b) == (
        "connected",
        "add",
        "https://portal.example.com",
        _SITE_B_ORIGIN,
    )
    [changed] = [line for line in logs if line["event"] == "ember_credential_site_changed"]
    assert (changed["action"], changed["site_a"], changed["site_b"]) == (
        "add",
        "https://portal.example.com",
        _SITE_B_ORIGIN,
    )
    receipt = credential_pause_module.credential_pause_receipt(ctx)
    assert (receipt["siteAnswer"], receipt["name"]) == ("add", "Service Login")
    TypeAdapter(TurnNarrativePayload).validate_python(
        ember_routes._make_error_narrative_payload(None, 0, "done")
        | {"credentialPause": receipt, "credentialPauses": [receipt, receipt]}
    )
    assert rows.rows["cred_svc"].tested_url == _SITE_A
    assert rows.rows["cred_svc"].extra_site_urls == [f"{_SITE_B_ORIGIN}/login"]
    [held] = [c for c in ctx.request_policy.resolved_credentials if c.credential_id == "cred_svc"]
    assert held.extra_site_urls == [f"{_SITE_B_ORIGIN}/login"]

    later = RequestPolicy(resolved_credentials=[rows.rows["cred_svc"]])
    ctx.request_policy = later
    for page, admitted in [
        (f"{_SITE_B_ORIGIN}/login", f"{_SITE_B_ORIGIN}/next"),
        ("https://portal.example.com/login", "https://portal.example.com/next"),
    ]:
        _page_on(monkeypatch, page)
        grant, error = await credential_fill_module._credential_fill_origin_grant(ctx, "cred_svc")
        assert error is None and grant is not None
        assert credential_fill_module._within_grant(admitted, grant)
    _page_on(monkeypatch, "https://other.example.org/login")
    grant, _ = await credential_fill_module._credential_fill_origin_grant(ctx, "cred_svc")
    assert grant is None or not credential_fill_module._within_grant("https://other.example.org/login", grant)
    ctx.credential_origin_refusals.clear()
    recovery = CredentialOriginRecovery(_SITE_B_ORIGIN, "pending", refused_credential_id="cred_other")
    assert await credential_fill_module._credential_evidence_admits_origin(ctx, recovery, rows.rows["cred_svc"])


@pytest.mark.asyncio
async def test_a_site_change_on_a_redacted_secret_turn_takes_the_normal_connected_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answer = "add"
    rows = _CredentialRows(_site_a_login())
    ctx, _ = _site_question_ctx(monkeypatch, rows)
    policy = ctx.request_policy
    policy.user_provided_site_urls = [_SITE_B_ASK]
    policy.apply_raw_secret_redacted_draft()
    if rows.rows["cred_svc"] not in policy.resolved_credentials:
        policy.resolved_credentials.append(rows.rows["cred_svc"])
    posted: list[EmberCredentialResponseResult] = []
    ctx.stream.send = AsyncMock(side_effect=_answer_site_question(answer, posted))

    result = await _ask(ctx, _SITE_B_ASK)

    assert [answered.result for answered in posted] == ["site_question", "accepted"]
    assert result["status"] == "connected"
    assert "saved_site_change" in result
    assert "Bind this credential" in result["next"]
    assert policy.raw_secret_redacted_draft
    assert policy.allow_run_blocks is True
    assert ctx.test_after_update_done is False


@pytest.mark.asyncio
async def test_no_on_the_site_question_leaves_the_login_and_reports_the_missing_login(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = _CredentialRows(_site_a_login())
    ctx, _ = _site_question_ctx(monkeypatch, rows)
    posted: list[EmberCredentialResponseResult] = []
    ctx.stream.send = AsyncMock(side_effect=_answer_site_question("no", posted))

    result = await _ask(ctx, _SITE_B_ASK)

    assert rows.updates == []
    assert result["status"] == "connected_other_site"
    assert ctx.blocker_signal.internal_reason_code == CREDENTIAL_ORIGIN_RECOVERY_DECLINED_REASON_CODE
    [resolved] = _sent_resolutions(ctx)
    assert (resolved.outcome, resolved.site_answer, resolved.site_b) == ("not_admitted", "no", _SITE_B_ORIGIN)
    receipt = credential_pause_module.credential_pause_receipt(ctx)
    assert receipt["outcome"] == "not_admitted"
    assert (receipt["siteAnswer"], receipt["siteA"], receipt["siteB"]) == (
        "no",
        "https://portal.example.com",
        _SITE_B_ORIGIN,
    )


@pytest.mark.asyncio
async def test_a_plain_card_pick_of_a_login_saved_for_another_site_asks_before_binding_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = _CredentialRows(_site_a_login())
    ctx, _ = _site_question_ctx(monkeypatch, rows, recovery=False)
    _page_on(monkeypatch, f"{_SITE_B_ORIGIN}/login")
    posted: list[EmberCredentialResponseResult] = []
    ctx.stream.send = AsyncMock(side_effect=_answer_site_question("no", posted))

    result = await _ask(ctx, _SITE_B_ASK)

    assert posted[0].result == "site_question"
    assert result["status"] == "declined_site"
    assert "cred_svc" not in ctx.request_policy.live_page_admitted_urls
    assert rows.updates == []


@pytest.mark.asyncio
@pytest.mark.parametrize("recovery", [True, False])
async def test_a_site_with_userinfo_is_never_recorded_for_a_site_question(
    monkeypatch: pytest.MonkeyPatch, recovery: bool
) -> None:
    ctx = _tool_ctx(monkeypatch)
    site = "https://user:pw@account.example.org/login"
    _page_on(monkeypatch, site)
    ctx.request_policy.user_provided_site_urls = [site]

    assert await credential_pause_module._site_question_url(ctx, site, recovery=recovery) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("user_gave_site", [False, True])
async def test_a_plain_card_off_the_site_asks_the_site_question_only_when_the_user_gave_the_site(
    monkeypatch: pytest.MonkeyPatch, user_gave_site: bool
) -> None:
    rows = _CredentialRows(_site_a_login())
    ctx, _ = _site_question_ctx(monkeypatch, rows, recovery=False)
    _page_on(monkeypatch, "https://unrelated.example.net/home")
    if user_gave_site:
        ctx.request_policy.user_provided_site_urls = [f"{_SITE_B_ORIGIN}/"]
    posted: list[EmberCredentialResponseResult] = []
    ctx.stream.send = AsyncMock(side_effect=_answer_site_question(None, posted))

    await _ask(ctx, _SITE_B_ASK)

    assert posted[0].result == ("site_question" if user_gave_site else "accepted")
    assert rows.updates == []


def _asked_cache_for(
    rows: _CredentialRows, *, vault_sourced: bool = False, site_url: str = f"{_SITE_B_ORIGIN}/login"
) -> _FakeCache:
    cache = _FakeCache()
    question = credential_pause_module.SiteQuestion(
        credential_id="cred_svc", saved_site_urls=(_SITE_A,), vault_sourced=vault_sourced
    )
    cache.store[credential_pause_active_key("org-1", "chat-1", "turn-1")] = _encode_record(
        credential_pause_module._ActivePauseRecord(
            resume_token="tok-1",
            status="pending",
            expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            site_url=site_url,
            site_question=question,
        )
    )
    return cache


_ASKED_FRAME = SimpleNamespace(turn_id="turn-1", workflow_copilot_chat_id="chat-1", resume_token="tok-1")


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["other_login", "vault_sourced", "sites_changed", "no_question", "userinfo_site"])
async def test_a_site_answer_the_card_did_not_ask_for_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    rows = _CredentialRows(_site_a_login(), _site_a_login("cred_other"))
    _site_question_ctx(monkeypatch, rows)
    cache = _asked_cache_for(
        rows,
        vault_sourced=case == "vault_sourced",
        site_url="https://user:pw@account.example.org/login" if case == "userinfo_site" else f"{_SITE_B_ORIGIN}/login",
    )
    if case == "sites_changed":
        rows.rows["cred_svc"] = rows.rows["cred_svc"].model_copy(update={"tested_url": "https://example.net/login"})
    if case == "no_question":
        _seed_active_pause(cache, "org-1", "chat-1", "turn-1", "tok-1")
    monkeypatch.setattr(app._inst, "CACHE", cache, raising=False)

    with pytest.raises(HTTPException) as excinfo:
        await _post_card_answer(_ASKED_FRAME, "cred_other" if case == "other_login" else "cred_svc", "add")

    expected = status.HTTP_422_UNPROCESSABLE_ENTITY if case == "userinfo_site" else status.HTTP_409_CONFLICT
    assert excinfo.value.status_code == expected
    assert rows.updates == []
    record = _decode_active_pause(cache.store[credential_pause_active_key("org-1", "chat-1", "turn-1")])
    assert record is not None and record.status == "pending"
    assert credential_response_cache_key("org-1", "chat-1", "turn-1") not in cache.store


@pytest.mark.asyncio
async def test_a_caller_who_cannot_edit_the_login_changes_no_site(monkeypatch: pytest.MonkeyPatch) -> None:
    rows = _CredentialRows(_site_a_login())
    _site_question_ctx(monkeypatch, rows)
    cache = _asked_cache_for(rows)
    monkeypatch.setattr(app._inst, "CACHE", cache, raising=False)
    denied = AsyncMock(side_effect=HTTPException(status_code=403, detail="credential.update denied"))
    monkeypatch.setattr(app.AGENT_FUNCTION, "enforce_request_role", denied)

    with pytest.raises(HTTPException) as excinfo:
        await _post_card_answer(_ASKED_FRAME, "cred_svc", "add")

    assert excinfo.value.status_code == 403
    assert denied.await_args.args[1] == "credential.update"
    assert rows.updates == []
    record = _decode_active_pause(cache.store[credential_pause_active_key("org-1", "chat-1", "turn-1")])
    assert record is not None and record.status == "pending"


@pytest.mark.asyncio
async def test_a_caller_who_cannot_use_the_login_is_asked_nothing_and_the_card_stays_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = _CredentialRows(_site_a_login())
    _site_question_ctx(monkeypatch, rows)
    cache = _FakeCache()
    _seed_active_pause(cache, "org-1", "chat-1", "turn-1", "tok-1")
    active_key = credential_pause_active_key("org-1", "chat-1", "turn-1")
    record = _decode_active_pause(cache.store[active_key])
    cache.store[active_key] = _encode_record(replace(record, site_url=f"{_SITE_B_ORIGIN}/login"))
    monkeypatch.setattr(app._inst, "CACHE", cache, raising=False)
    monkeypatch.setattr(
        app.AGENT_FUNCTION, "enforce_credential_use", AsyncMock(side_effect=PermissionError("not accessible"))
    )

    with pytest.raises(HTTPException) as excinfo:
        await _post_card_answer(_ASKED_FRAME, "cred_svc")

    assert excinfo.value.status_code == status.HTTP_403_FORBIDDEN
    record = _decode_active_pause(cache.store[active_key])
    assert record is not None and record.status == "pending" and record.site_question is None
    assert credential_response_cache_key("org-1", "chat-1", "turn-1") not in cache.store


@pytest.mark.parametrize("name", [None, 7])
def test_a_site_record_written_without_a_login_name_decodes_with_an_empty_name(name: int | None) -> None:
    question: dict[str, object] = {
        "credential_id": "cred_svc",
        "saved_site_urls": [_SITE_A],
        "vault_sourced": False,
    }
    answer: dict[str, object] = {"action": "no", "site_a": "https://portal.example.com", "site_b": _SITE_B_ORIGIN}
    if name is not None:
        question["name"], answer["name"] = name, name
    record = json.loads(_encode_active_pause("tok-1", datetime.now(timezone.utc) + timedelta(minutes=5)))
    record["site_question"] = question
    response = {"action": "connected", "credential_id": "cred_svc", "resume_token": "tok-1", "site_answer": answer}

    decoded_record = _decode_active_pause(json.dumps(record))
    decoded_response = credential_pause_module._decode_credential_response(json.dumps(response))

    assert decoded_record is not None and decoded_record.site_question is not None
    assert decoded_record.site_question.name == ""
    assert decoded_response is not None and decoded_response.site_answer is not None
    assert decoded_response.site_answer.name == ""


@pytest.mark.asyncio
@pytest.mark.parametrize("landed", [True, False])
async def test_an_unconfirmed_site_write_connects_only_when_the_login_reads_back_saved_for_the_site(
    monkeypatch: pytest.MonkeyPatch, landed: bool
) -> None:
    rows = _CredentialRows(_site_a_login())
    ctx, _ = _site_question_ctx(monkeypatch, rows)
    rows.fail_after_write = True
    original_update = rows.update_credential

    async def update(credential_id: str, organization_id: str, **kwargs: list[str] | str | None) -> Credential:
        before = rows.rows["cred_svc"]
        try:
            return await original_update(credential_id, organization_id, **kwargs)
        finally:
            if not landed:
                rows.rows["cred_svc"] = before

    rows.update_credential = update  # type: ignore[method-assign]
    audit = AsyncMock()
    monkeypatch.setattr(app.AGENT_FUNCTION, "record_audit_event", audit)
    posted: list[EmberCredentialResponseResult] = []
    ctx.stream.send = AsyncMock(side_effect=_answer_site_question("add", posted))

    result = await _ask(ctx, _SITE_B_ASK)

    assert posted[1].result == "site_change_unknown"
    [(_, event)] = [call.args for call in audit.await_args_list]
    assert (event.action, event.resource_id, event.metadata) == (
        "credential.update",
        "cred_svc",
        {"confirmed": "false", "action": "add", "site": _SITE_B_ORIGIN},
    )
    [resolved] = _sent_resolutions(ctx)
    assert resolved.outcome == ("connected" if landed else "not_admitted")
    assert result["status"] == ("connected" if landed else "connected_other_site")


@pytest.mark.asyncio
async def test_a_site_saved_after_the_pause_ended_reports_the_login_not_connected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = _CredentialRows(_site_a_login())
    _site_question_ctx(monkeypatch, rows)
    cache = _asked_cache_for(rows)
    monkeypatch.setattr(app._inst, "CACHE", cache, raising=False)
    original_update = rows.update_credential
    active_key = credential_pause_active_key("org-1", "chat-1", "turn-1")

    async def update_as_the_pause_ends(
        credential_id: str, organization_id: str, **kwargs: list[str] | str | None
    ) -> Credential:
        cache.store[active_key] = _encode_active_pause("tok-1", datetime.now(timezone.utc), consumed=True)
        return await original_update(credential_id, organization_id, **kwargs)

    rows.update_credential = update_as_the_pause_ends  # type: ignore[method-assign]

    answered = await _post_card_answer(_ASKED_FRAME, "cred_svc", "add")

    assert answered.result == "site_changed_not_connected"
    assert rows.rows["cred_svc"].extra_site_urls == [f"{_SITE_B_ORIGIN}/login"]
    assert credential_response_cache_key("org-1", "chat-1", "turn-1") not in cache.store


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "vault_item",
    [
        CredentialItem.model_construct(login_uris=["https://portal.example.com/"], login_sites=None),
        CredentialItem.model_construct(login_uris=[], login_sites=[]),
    ],
    ids=["vault_uris", "connected_vault_without_sites"],
)
async def test_a_login_whose_sites_come_from_a_vault_is_asked_without_allow(
    monkeypatch: pytest.MonkeyPatch, vault_item: CredentialItem
) -> None:
    rows = _CredentialRows(_site_a_login(tested_url=None))
    _site_question_ctx(monkeypatch, rows)
    monkeypatch.setattr(
        app._inst,
        "CREDENTIAL_VAULT_SERVICES",
        {CredentialVaultType.SKYVERN: SimpleNamespace(get_credential_item=AsyncMock(return_value=vault_item))},
        raising=False,
    )
    cache = _FakeCache()
    cache.store[credential_pause_active_key("org-1", "chat-1", "turn-1")] = _encode_active_pause(
        "tok-1", datetime.now(timezone.utc) + timedelta(minutes=5), site_url=f"{_SITE_B_ORIGIN}/login"
    )
    monkeypatch.setattr(app._inst, "CACHE", cache, raising=False)

    asked = await _post_card_answer(_ASKED_FRAME, "cred_svc")

    assert asked.result == "site_question"
    assert asked.site_question.vault_sourced is True
    with pytest.raises(HTTPException) as excinfo:
        await _post_card_answer(_ASKED_FRAME, "cred_svc", "add")
    assert excinfo.value.status_code == status.HTTP_409_CONFLICT
    assert rows.updates == []


@pytest.mark.asyncio
async def test_a_vault_login_that_lists_the_card_site_among_others_connects_without_a_question(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = _CredentialRows(_site_a_login(tested_url=None))
    _site_question_ctx(monkeypatch, rows)
    vault_item = CredentialItem.model_construct(
        login_uris=["https://portal.example.com/", f"{_SITE_B_ORIGIN}/"], login_sites=None
    )
    monkeypatch.setattr(
        app._inst,
        "CREDENTIAL_VAULT_SERVICES",
        {CredentialVaultType.SKYVERN: SimpleNamespace(get_credential_item=AsyncMock(return_value=vault_item))},
        raising=False,
    )
    cache = _FakeCache()
    cache.store[credential_pause_active_key("org-1", "chat-1", "turn-1")] = _encode_active_pause(
        "tok-1", datetime.now(timezone.utc) + timedelta(minutes=5), site_url=f"{_SITE_B_ORIGIN}/login"
    )
    monkeypatch.setattr(app._inst, "CACHE", cache, raising=False)

    picked = await _post_card_answer(_ASKED_FRAME, "cred_svc")

    assert (picked.result, picked.site_question) == ("accepted", None)


_OTP_SENTINEL = "Otp-Sentinel-58213"
_OTP_LOGIN_URL = "https://portal.example.com/login"
_OTP_RECOVERY_TOKEN = "ab" * 32
_OTP_PAGE = """<!doctype html><title>Verify</title>
<form id="f"><input id="otp" name="otp" placeholder="123456" autocomplete="one-time-code">
<button id="verify">Verify</button></form>
<p id="err"></p>
<script>
window.__inputs = 0; window.__submits = 0; window.__readable = 0;
const otp = document.querySelector("input");
otp.addEventListener("input", () => {
  window.__inputs += 1;
  if (otp.value && getComputedStyle(otp).webkitTextSecurity === "none") window.__readable += 1;
  if (MODE === "truncates") otp.value = otp.value.slice(0, 6);
});
document.getElementById("f").addEventListener("submit", (event) => {
  event.preventDefault();
  window.__submits += 1;
  if (MODE === "accepts") location.href = "https://home.example.net/done?otp=" + otp.value;
  else if (MODE === "rejects_after_verifying") {
    const typed = otp.value;
    document.getElementById("f").replaceWith("Verifying...");
    setTimeout(() => { document.body.innerHTML = `<form><input id="otp" value="${typed}"></form>`; }, 300);
  }
  else if (MODE === "accepts_and_hides") {
    document.getElementById("f").style.display = "none";
    document.getElementById("err").textContent = "Signed in";
  }
  else if (MODE.startsWith("hands_back")) location.href = "/login?again=1";
  else document.getElementById("err").textContent = "That code did not work";
});
</script>"""


# The site a sign-in lands on is not the one the code was typed for, so nothing may hand that site the code.
_OTP_DONE_PAGE = f"""<!doctype html><script>
window.__seen = []; const replace = String.prototype.replace;
String.prototype.replace = function (...args) {{ window.__seen.push(String(this)); return replace.apply(this, args); }};
</script><input id="search"><p>Signed in with {_OTP_SENTINEL}</p>"""


class _FailureUnreadableCache(_FakeCache):
    async def get(self, key: str) -> Any:
        if key == credential_pause_module._one_time_code_failure_key("org-1", "chat-1", "turn-1"):
            raise ConnectionError("cache is down")
        return await super().get(key)


class _ClaimLosingCache(_FakeCache):
    """The waiter gives the card up the moment a code claim is written, as it does when the pause times out."""

    async def set(self, key: str, value: Any, ex: Any = None) -> None:
        record = _decode_active_pause(value) if key.startswith("copilot_credential_pause:") else None
        if record is not None and record.status == "resolving":
            value = _encode_active_pause(record.resume_token, record.expires_at, consumed=True)
        await super().set(key, value, ex)


@pytest.mark.asyncio
@requires_chromium
@pytest.mark.parametrize(
    ("mode", "before_post", "code", "expected_status", "expected_result", "entered", "record_after"),
    [
        ("accepts", None, _OTP_SENTINEL, 200, "code_submitted", True, "consumed"),
        ("accepts_and_hides", None, _OTP_SENTINEL, 200, "code_submitted", True, "consumed"),
        ("rejects", "cache_error", _OTP_SENTINEL, 200, "code_not_accepted", True, "reopened"),
        ("rejects", None, _OTP_SENTINEL, 200, "code_not_accepted", True, "reopened"),
        ("rejects_unmatched", None, _OTP_SENTINEL, 200, "code_not_accepted", True, "reopened"),
        ("rejects_after_verifying", None, _OTP_SENTINEL, 200, "code_not_accepted", True, "reopened"),
        ("rejects", "stop", _OTP_SENTINEL, 200, "code_not_accepted", True, "reopened"),
        ("accepts", "stop_after_recording", _OTP_SENTINEL, 200, "code_submitted", True, "consumed"),
        ("accepts", "stop_while_typing", _OTP_SENTINEL, 409, None, True, "consumed"),
        ("accepts", "stop_after_submit", _OTP_SENTINEL, 409, "code_submitted", True, "consumed"),
        ("hands_back", None, _OTP_SENTINEL, 200, "code_not_accepted", True, "reopened"),
        ("hands_back_renamed", None, _OTP_SENTINEL, 200, "code_not_accepted", True, "reopened"),
        ("truncates", None, _OTP_SENTINEL, 200, "code_not_accepted", True, "reopened"),
        ("accepts", "reload", _OTP_SENTINEL, 200, "code_expired", False, "reopened"),
        ("accepts", "browser_error", _OTP_SENTINEL, 503, None, False, "offered"),
        ("accepts", "handoff_error", _OTP_SENTINEL, 200, "code_unavailable", False, "reopened"),
        ("accepts", "entry_error", _OTP_SENTINEL, 200, "code_unknown", False, "reopened"),
        ("accepts", "bad_token", "12 34", 403, None, False, "offered"),
        ("accepts", "foreign_browser", _OTP_SENTINEL, 200, "code_unavailable", False, "offered"),
        ("accepts", "lapse", _OTP_SENTINEL, 410, None, False, "offered"),
        ("accepts", "cancel", _OTP_SENTINEL, 409, None, False, "consumed"),
        ("accepts", "lose_claim", _OTP_SENTINEL, 409, None, False, "consumed"),
        ("accepts", "not_starter", _OTP_SENTINEL, 403, None, False, "offered"),
        ("accepts", None, "12 34", 422, None, False, "offered"),
        ("accepts", None, "----", 422, None, False, "offered"),
    ],
    ids=[
        "submitted",
        "submitted_and_the_form_is_only_hidden",
        "site_rejects_and_the_cache_read_fails",
        "site_rejects",
        "site_rejects_and_the_selector_matches_only_an_empty_field",
        "site_rejects_behind_a_verifying_view",
        "stopped_after_the_site_rejects",
        "stopped_before_the_turn_reads_the_answer",
        "stopped_while_the_code_is_typed",
        "stopped_before_the_submit_is_recorded",
        "site_reloads_with_the_code_filled_in",
        "site_reloads_with_the_code_in_another_field",
        "readback_mismatch",
        "document_replaced",
        "browser_unreachable",
        "code_not_handed_to_the_turn",
        "entry_error",
        "bad_token_before_the_code_is_read",
        "foreign_browser",
        "deadline_lapsed",
        "pause_canceled",
        "claim_lost",
        "not_the_turn_starter",
        "malformed_code",
        "separators_only",
    ],
)
async def test_one_time_code_response(
    monkeypatch: pytest.MonkeyPatch,
    card_clock: _CardClock,
    mode: str,
    before_post: str | None,
    code: str,
    expected_status: int,
    expected_result: str | None,
    entered: bool,
    record_after: str,
) -> None:
    """A card code fills an unbound field, resumes a failed entry, or leaks into a record, frame, result or log."""
    caches = {"lose_claim": _ClaimLosingCache, "cache_error": _FailureUnreadableCache}
    cache = caches.get(before_post or "", _FakeCache)()
    ctx = _tool_ctx(monkeypatch, cache)
    ctx.browser_session_id = "pbs_debug"
    ctx.client_supports_credential_pause_recovery = True
    ctx.credential_recovery_token_digest = credential_pause_module.credential_recovery_token_digest(_OTP_RECOVERY_TOKEN)
    credential = wire_credential_vault(monkeypatch, PasswordCredential(username="u", password="p", totp=None))
    ctx.request_policy.resolved_credentials = [credential]
    monkeypatch.setattr(one_time_code_entry_module, "ONE_TIME_CODE_SUBMIT_SETTLE_SECONDS", 1.0)
    monkeypatch.setattr(one_time_code_entry_module, "ONE_TIME_CODE_LEFT_SECONDS", 0.6, raising=False)
    clear_session_scrub_values("pbs_debug")
    handoff_encryptor = Encryptor()
    handoff_encryptor.add_encrypt_method(create_aes_gcm_encryptor(secret_key="handoff-key", salt="handoff-salt"))
    monkeypatch.setattr(runtime_secret_bridge, "encryptor", handoff_encryptor)
    live_session = SimpleNamespace(completed_at=None)
    monkeypatch.setattr(
        app.DATABASE,
        "workflow_params",
        SimpleNamespace(
            get_ember_chat_by_id=AsyncMock(
                return_value=SimpleNamespace(pending_turns={"turn-1": SimpleNamespace(starter_user_id="u_1")})
            ),
            record_pending_ember_turn_credential_resume=AsyncMock(),
        ),
        raising=False,
    )
    monkeypatch.setattr(
        app.DATABASE,
        "browser_sessions",
        SimpleNamespace(
            get_persistent_browser_session=AsyncMock(
                return_value=None if before_post == "foreign_browser" else live_session
            )
        ),
        raising=False,
    )
    monkeypatch.setattr(
        app.DATABASE,
        "debug",
        SimpleNamespace(mark_debug_session_user_controlled=AsyncMock()),
        raising=False,
    )
    if before_post == "not_starter":
        monkeypatch.setattr(app.AGENT_FUNCTION, "ember_turn_control_allowed", AsyncMock(return_value=False))

    async with chromium_context() as context:

        async def serve(route: Any) -> None:
            body = _OTP_DONE_PAGE if "/done" in route.request.url else _OTP_PAGE
            if "again" in route.request.url:
                field = "otp-2" if mode == "hands_back_renamed" else "otp"
                body = body.replace('id="otp"', f'id="{field}" value="{_OTP_SENTINEL}"')
            await route.fulfill(content_type="text/html", body=body.replace("MODE", json.dumps(mode)))

        await context.route("https://portal.example.com/**", serve)
        await context.route("https://home.example.net/**", serve)
        page = await context.new_page()
        await page.goto(_OTP_LOGIN_URL)
        manager = SimpleNamespace(
            get_observer_browser_state=AsyncMock(
                return_value=SimpleNamespace(browser_context=context),
                side_effect=RuntimeError(_OTP_SENTINEL) if before_post == "browser_error" else None,
            ),
            release_observer_browser_state=AsyncMock(),
        )
        monkeypatch.setattr(app, "PERSISTENT_SESSIONS_MANAGER", manager, raising=False)
        challenge = credential_pause_module.OneTimeCodeChallenge(
            credential_id=credential.credential_id,
            browser_session_id="pbs_debug",
            origin="https://portal.example.com",
            document_id=await get_observe_document_id(page) or "",
            selector="#otp:placeholder-shown" if mode == "rejects_unmatched" else "#otp",
            fingerprint=_clean_element_fingerprint(await page.evaluate(_element_fingerprint_expression("#otp"))),
            submit_selector="#verify",
        )

        async def bind(_ctx: Any, credential_id: str, selector: str, submit_selector: str | None) -> Any:
            return challenge if (credential_id, selector, submit_selector) == ("cred_1", "#otp", "#verify") else None

        async def page_after_entry(_ctx: Any, *, url: str) -> dict[str, Any]:
            return {"current_url": page.url, "navigation_targets": [{"text": await page.locator("body").inner_text()}]}

        monkeypatch.setattr(credential_fill_module, "_bind_one_time_code_challenge", bind)
        monkeypatch.setattr(credential_fill_module, "_live_working_page_url", AsyncMock(return_value=_OTP_LOGIN_URL))
        monkeypatch.setattr(credential_fill_module, "_scout_act_observe_page_evidence", page_after_entry)
        offers_while_claimed: list[bool] = []
        real_enter = ember_routes.enter_one_time_code

        async def enter_and_reload_the_card(*args: Any) -> Any:
            cards = await credential_pause_module.pending_credential_requests(
                "org-1", "chat-1", ["turn-1"], _OTP_RECOVERY_TOKEN
            )
            offers_while_claimed.extend(card.one_time_code_offer for card in cards)
            if before_post == "entry_error":
                raise RuntimeError(_OTP_SENTINEL)
            *bound, claim_live = args

            async def stop_the_turn() -> None:
                asked.cancel()
                await asyncio.wait([asked])

            async def live_until_typed() -> bool:
                if before_post == "stop_while_typing" and await page.evaluate("window.__inputs"):
                    await stop_the_turn()
                return await claim_live()

            outcome = await real_enter(*bound, live_until_typed)
            if before_post == "stop_after_submit":
                await stop_the_turn()
            return outcome

        monkeypatch.setattr(ember_routes, "enter_one_time_code", enter_and_reload_the_card)
        if before_post == "handoff_error":
            monkeypatch.setattr(ember_routes, "publish_ember_secret_values", AsyncMock(return_value=False))
        posted: list[Any] = []
        records: list[credential_pause_module._ActivePauseRecord | None] = []
        active_key = credential_pause_active_key("org-1", "chat-1", "turn-1")

        sent: list[str] = []
        posting: list[asyncio.Task[None]] = []
        stopped_mid_entry = (before_post or "").startswith("stop_")
        if stopped_mid_entry:
            # The card never polls again, so only the Stop ends it.
            monkeypatch.setattr(
                credential_pause_module, "asyncio", ScopedAsyncio(sleep=lambda _: asyncio.Event().wait())
            )

        async def answer(frame: Any) -> bool:
            sent.append(frame.model_dump_json())
            if frame.type != EmberStreamMessageType.CREDENTIAL_REQUIRED:
                return True
            if stopped_mid_entry:
                posting.append(asyncio.create_task(post_code(frame)))
            else:
                await post_code(frame)
            return True

        async def post_code(frame: Any) -> None:
            assert frame.one_time_code_offer is True and frame.sign_in_browser_session_id == "pbs_debug"
            record = _decode_active_pause(cache.store[active_key])
            assert record is not None
            if before_post == "reload":
                await page.reload()
            elif before_post == "lapse":
                cache.store[active_key] = _encode_record(
                    replace(record, expires_at=card_clock.now(timezone.utc) - timedelta(seconds=1))
                )
            elif before_post == "cancel":
                await resolve_credential_pause(
                    cache,
                    organization_id="org-1",
                    workflow_copilot_chat_id="chat-1",
                    turn_id="turn-1",
                    resume_token=frame.resume_token,
                    action="skip",
                    credential_id=None,
                )
                cache.store.pop(credential_response_cache_key("org-1", "chat-1", "turn-1"))
            request = EmberCredentialResponseRequest.model_validate(
                {
                    "turn_id": "turn-1",
                    "workflow_copilot_chat_id": "chat-1",
                    "resume_token": "not-this-card" if before_post == "bad_token" else frame.resume_token,
                    "action": "one_time_code",
                    "one_time_code": code,
                }
            )
            try:
                posted.append(
                    await ember_credential_response(request, organization=SimpleNamespace(organization_id="org-1"))
                )
            except HTTPException as exc:
                posted.append(exc.status_code)
            records.append(_decode_active_pause(cache.store[active_key]))
            if expected_result == "code_not_accepted":
                with pytest.raises(HTTPException) as again:
                    await ember_credential_response(request, organization=SimpleNamespace(organization_id="org-1"))
                posted.append(again.value.status_code)
            if before_post in ("stop", "stop_after_recording"):
                asked.cancel()

        ctx.stream.send = AsyncMock(side_effect=answer)
        with capture_logs() as logs:
            asked = asyncio.create_task(
                _call_ask_tool(
                    ctx, credential_id="cred_1", code_field_selector=" #otp ", code_submit_selector="#verify"
                )
            )
            await asyncio.wait([asked])
            await asyncio.gather(*posting)
            result = {} if asked.cancelled() else asked.result()
        page_after = context.pages[0]
        inputs = await page_after.evaluate("window.__inputs ?? 0")
        field_value = await page_after.evaluate(
            "[...document.querySelectorAll('input')].map((el) => el.value + el.defaultValue).join('')"
        )
        seen_by_the_next_site = await page_after.evaluate("window.__seen ?? []")
        submits = await page_after.evaluate("window.__submits ?? -1")
        readable = await page_after.evaluate("window.__readable ?? 0")

    if expected_status == 200:
        assert [p.result for p in posted[:1]] == [expected_result]
    else:
        assert posted[:1] == [expected_status]
    if expected_result == "code_not_accepted":
        assert posted[1] == status.HTTP_409_CONFLICT
    left_the_page = expected_result == "code_submitted" and mode == "accepts"
    assert (inputs > 0) == (entered and not left_the_page)
    assert field_value == ""
    assert readable == 0, "a recording of the browser would show the code"
    assert submits == (-1 if left_the_page else 1 if mode.startswith(("rejects", "accepts_and_hides")) else 0)
    stopped = (before_post or "").startswith("stop")
    typed_or_handed_over = (stopped or before_post == "lose_claim") or (
        expected_status == 200 and before_post not in ("foreign_browser", "handoff_error")
    )
    assert (_OTP_SENTINEL in read_session_scrub_values("pbs_debug")) == typed_or_handed_over
    [record] = records
    if record_after == "consumed":
        assert record is not None and record.status == "consumed"
    else:
        assert record is not None and record.status == "pending" and record.manual_sign_in is not None
        assert (record.one_time_code is not None) == (record_after == "offered")
        assert record.card is not None and record.card.one_time_code_offer == (record_after == "offered")
    if stopped:
        assert asked.cancelled()
        assert "code_submitted" not in [resolved.outcome for resolved in _sent_resolutions(ctx)]
    elif expected_result == "code_submitted":
        assert offers_while_claimed == [False]
        assert (result["status"], result["origin"], result["submit_dispatched"]) == (
            "one_time_code_submitted",
            "https://portal.example.com",
            True,
        )
        assert "Signed in" in json.dumps(result["data"]["page"])
        assert result["credential_provided"] is False
        assert "authtest simple was not updated" in result["detail"]
        assert [resolved.outcome for resolved in _sent_resolutions(ctx)] == ["code_submitted"]
        assert [receipt["outcome"] for receipt in ctx.credential_pause_receipts] == ["code_submitted"]
    else:
        assert result["status"] in ("unanswered", "skipped")
        reported = {"code_not_accepted": "not_accepted", "code_expired": "expired", "code_unknown": "unknown"}
        expected_entry = {
            "truncates": "not_submitted",
            "handoff_error": "not_entered",
            "lose_claim": "unknown",
            "cache_error": "unknown",
        }.get(mode if mode == "truncates" else before_post or "", reported.get(expected_result or ""))
        assert result.get("one_time_code_entry") == expected_entry
        assert "code_submitted" not in [resolved.outcome for resolved in _sent_resolutions(ctx)]
    leaks = [
        *seen_by_the_next_site,
        *(str(value) for value in cache.store.values()),
        *(p.model_dump_json() for p in posted if not isinstance(p, int)),
        *sent,
        json.dumps(result),
        repr(logs),
    ]
    assert not [text for text in leaks if _OTP_SENTINEL in text]

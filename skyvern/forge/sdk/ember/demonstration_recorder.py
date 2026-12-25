from __future__ import annotations

import asyncio
import base64
import contextlib
import functools
import json
import mimetypes
import re
import secrets
import time
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from typing import Any, Literal, cast
from urllib.parse import urlsplit

import structlog
from playwright.async_api import BrowserContext
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Page

from skyvern.cli.core.localhost import is_localhost_url
from skyvern.config import settings
from skyvern.exceptions import BlockedHost, SkyvernHTTPException
from skyvern.forge import app
from skyvern.forge.sdk.cache.base import BaseCache
from skyvern.forge.sdk.cache.process_local import ProcessLocalCache
from skyvern.forge.sdk.cache.server_processes import server_runs_one_process
from skyvern.forge.sdk.core.event_source_stream import EventSourceStream
from skyvern.forge.sdk.ember.agent_context import ScoutedInteraction
from skyvern.forge.sdk.ember.config import ALL_BLOCK_FAMILIES, AuthoringCapability
from skyvern.forge.sdk.ember.context import EmberContext
from skyvern.forge.sdk.ember.credential_pause import apply_connected_credential_to_policy
from skyvern.forge.sdk.ember.credential_resolution import load_credentials, safe_admitted_url
from skyvern.forge.sdk.ember.demonstration_tap import DEMONSTRATION_MAX_EVENTS, PageTap, TapEvent
from skyvern.forge.sdk.ember.request_policy import RequestPolicy
from skyvern.forge.sdk.ember.runtime import (
    end_minted_browser_renewals,
    record_attached_browser_driver,
    resolve_persistent_browser_state,
    start_browser_driver_release,
    wait_for_driver_releases,
)
from skyvern.forge.sdk.ember.secret_scrub import scrub_secrets_from_structure
from skyvern.forge.sdk.ember.tools.credential_fill import fill_credential_field
from skyvern.forge.sdk.schemas.ember import EmberDemonstrationControlRequest
from skyvern.forge.sdk.streaming.user_control import mark_user_ever_controlled
from skyvern.services import uploaded_file_service
from skyvern.utils.raw_secret_redaction import redact_raw_secrets_for_prompt
from skyvern.utils.url_validators import validate_fetch_url

LOG = structlog.get_logger()
_SHIELDED_TASKS: set[asyncio.Task[Any]] = set()


async def finish_shielded(coro: Coroutine[Any, Any, Any]) -> Any:
    # The loop keeps only weak task references, so a shielded task outliving its cancelled caller needs a strong one.
    task = asyncio.ensure_future(coro)
    _SHIELDED_TASKS.add(task)
    task.add_done_callback(_SHIELDED_TASKS.discard)
    return await asyncio.shield(task)


DEMONSTRATION_TTL = timedelta(hours=2)
DEMONSTRATION_CANCELLED_TTL = timedelta(seconds=60)
DEMONSTRATION_MAX_CONTROLS = 200
# Notes have their own budget so a narrated recording cannot use up the card's browser controls.
DEMONSTRATION_MAX_NOTE_CONTROLS = 300
# The desktop app sends the person's steps outside the browser in batches of up to 100, a few times a second.
DEMONSTRATION_MAX_DESKTOP_CONTROLS = 600
# Past this a note starts a new step, so one merged note stays a reasonable size for the secret screen.
DEMONSTRATION_MAX_MERGED_NOTE_CHARS = 4000
DEMONSTRATION_MAX_VALUE_CHARS = 100_000
DEMONSTRATION_POLL_SECONDS = 0.25
DEMONSTRATION_OWNER_REFRESH_SECONDS = 5
DEMONSTRATION_OWNER_LIVE_SECONDS = 20
DEMONSTRATION_MAX_SECONDS = 30 * 60
DEMONSTRATION_REPLAY_LEASE = timedelta(minutes=5)
DEMONSTRATION_RESTART_LEASE = timedelta(minutes=5)
# Each action is its own item, so this holds about 25 full recordings at once.
_PROCESS_DEMONSTRATION_CACHE = ProcessLocalCache(maxsize=25 * DEMONSTRATION_MAX_EVENTS)


def demonstration_cache() -> BaseCache | None:
    """Where demonstrations live: the shared cache, or this process when it is the server's only one."""
    if app.CACHE is not None and app.CACHE.is_shared:
        return app.CACHE
    if not server_runs_one_process():
        return None
    _log_process_demonstration_cache()
    return _PROCESS_DEMONSTRATION_CACHE


@functools.cache
def _log_process_demonstration_cache() -> None:
    LOG.warning(
        "Ember demonstrations use this process's memory; set WEB_CONCURRENCY if the server runs several processes"
    )


_DESCRIBE_FILE_INPUT = (
    "function() { const tap = globalThis.__skyvernDemoTap; "
    "return tap ? {selector: tap.selectorFor(this), label: tap.labelFor(this) || ''} : null; }"
)
# Built in the page rather than DOM.setFileInputFiles, which takes a path on the browser's host.
_ATTACH_FILE = """function(name, type, data) {
  const bytes = Uint8Array.from(atob(data), (char) => char.charCodeAt(0));
  const transfer = new DataTransfer();
  transfer.items.add(new File([bytes], name, {type}));
  this.files = transfer.files;
  this.dispatchEvent(new Event("input", {bubbles: true, composed: true}));
  this.dispatchEvent(new Event("change", {bubbles: true}));
  return this.files.length;
}"""

DemonstrationStatus = Literal["recording", "stopping", "stopped", "replaying", "consumed", "cancelled"]
DemonstrationStopReason = Literal[
    "stopped", "cancelled", "disconnected", "browser_gone", "time_limit", "event_limit", "consumed"
]


@dataclass
class DemonstrationRecord:
    workflow_permanent_id: str
    browser_session_id: str
    status: DemonstrationStatus
    event_count: int
    owner: str | None
    owner_seen_at: datetime | None
    final_url: str | None
    stop_reason: DemonstrationStopReason | None = None
    insertion: dict[str, str | None] | None = None
    replay_started_at: datetime | None = None
    replay_token: str | None = None
    recording_started_at: datetime | None = None
    value_chars: int = 0
    # The person who started the demonstration; None for an organization key, a bare scoped key, or a record from before
    # this was kept.
    human_user_id: str | None = None
    # Another member sent a note, upload or browser control, so the replayed turn is not only the starter's request.
    steered_by_another: bool = False
    # The page the old browser showed, for the recorder that resumes in the new browser.
    reopen_url: str | None = None
    # The recording is stopped while its browser restarts; until then another recording cannot discard it.
    restarting_until: datetime | None = None
    # The person chose to show their computer, so the recording goes on when the editor's browser ends or changes.
    computer: bool = False


@dataclass(frozen=True)
class DemonstrationClaim:
    demonstration_id: str
    owner: str
    resumed: bool
    control_cursor: int
    reopen_url: str | None = None
    computer: bool = False


class DemonstrationRejection(Exception):
    def __init__(self, status_code: HTTPStatus, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class _NoopStream:
    async def send(self, data: Any) -> bool:
        return True

    async def is_disconnected(self) -> bool:
        return False

    async def close(self) -> None:
        return None


EMBER_DEMONSTRATION_BROWSER_KEY_PREFIX = "copilot_demonstration_browser"
EMBER_DEMONSTRATION_COMPUTER_KEY_PREFIX = "copilot_demonstration_computer"
EMBER_DEMONSTRATION_CONTROLS_KEY_PREFIX = "copilot_demonstration_controls"
EMBER_DEMONSTRATION_EVENT_KEY_PREFIX = "copilot_demonstration_event"
EMBER_DEMONSTRATION_KEY_PREFIX = "copilot_demonstration"
EMBER_DEMONSTRATION_LOCK_KEY_PREFIX = "copilot_demonstration_lock"


def demonstration_record_key(organization_id: str, demonstration_id: str) -> str:
    return f"{EMBER_DEMONSTRATION_KEY_PREFIX}:{organization_id}:{demonstration_id}"


def demonstration_event_key(organization_id: str, demonstration_id: str, seq: int) -> str:
    return f"{EMBER_DEMONSTRATION_EVENT_KEY_PREFIX}:{organization_id}:{demonstration_id}:{seq}"


def demonstration_controls_key(organization_id: str, demonstration_id: str) -> str:
    return f"{EMBER_DEMONSTRATION_CONTROLS_KEY_PREFIX}:{organization_id}:{demonstration_id}"


def demonstration_lock_key(organization_id: str, demonstration_id: str) -> str:
    return f"{EMBER_DEMONSTRATION_LOCK_KEY_PREFIX}:{organization_id}:{demonstration_id}"


def demonstration_browser_key(organization_id: str, browser_session_id: str) -> str:
    return f"{EMBER_DEMONSTRATION_BROWSER_KEY_PREFIX}:{organization_id}:{browser_session_id}"


def demonstration_computer_key(organization_id: str, workflow_permanent_id: str, human_user_id: str | None) -> str:
    return f"{EMBER_DEMONSTRATION_COMPUTER_KEY_PREFIX}:{organization_id}:{workflow_permanent_id}:{human_user_id or ''}"


def encode_demonstration_record(record: DemonstrationRecord) -> str:
    return json.dumps(
        {
            "workflow_permanent_id": record.workflow_permanent_id,
            "browser_session_id": record.browser_session_id,
            "status": record.status,
            "event_count": record.event_count,
            "owner": record.owner,
            "owner_seen_at": record.owner_seen_at.isoformat() if record.owner_seen_at else None,
            "final_url": record.final_url,
            "stop_reason": record.stop_reason,
            "insertion": record.insertion,
            "replay_started_at": record.replay_started_at.isoformat() if record.replay_started_at else None,
            "replay_token": record.replay_token,
            "recording_started_at": record.recording_started_at.isoformat() if record.recording_started_at else None,
            "value_chars": record.value_chars,
            "human_user_id": record.human_user_id,
            "steered_by_another": record.steered_by_another,
            "reopen_url": record.reopen_url,
            "restarting_until": record.restarting_until.isoformat() if record.restarting_until else None,
            "computer": record.computer,
        },
        separators=(",", ":"),
    )


def decode_demonstration_record(raw: Any) -> DemonstrationRecord | None:
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    workflow_permanent_id = data.get("workflow_permanent_id")
    browser_session_id = data.get("browser_session_id")
    record_status = data.get("status")
    event_count = data.get("event_count")
    if (
        not isinstance(workflow_permanent_id, str)
        or not isinstance(browser_session_id, str)
        or record_status not in {"recording", "stopping", "stopped", "replaying", "consumed", "cancelled"}
        or not isinstance(event_count, int)
        or isinstance(event_count, bool)
        or event_count < 0
    ):
        return None
    owner = data.get("owner")
    final_url = data.get("final_url")
    owner_seen_at = _decode_timestamp(data.get("owner_seen_at"))
    replay_started_at = _decode_timestamp(data.get("replay_started_at"))
    return DemonstrationRecord(
        workflow_permanent_id=workflow_permanent_id,
        browser_session_id=browser_session_id,
        status=record_status,
        event_count=event_count,
        owner=owner if isinstance(owner, str) else None,
        owner_seen_at=owner_seen_at,
        final_url=final_url if isinstance(final_url, str) else None,
        value_chars=data["value_chars"] if isinstance(data.get("value_chars"), int) else 0,
        stop_reason=(
            data.get("stop_reason")
            if data.get("stop_reason")
            in {"stopped", "cancelled", "disconnected", "browser_gone", "time_limit", "event_limit", "consumed"}
            else None
        ),
        insertion=(
            {
                key: value
                for key, value in data["insertion"].items()
                if key in {"after_label", "before_label", "replace_label"} and (isinstance(value, str) or value is None)
            }
            if isinstance(data.get("insertion"), dict)
            else None
        ),
        replay_started_at=replay_started_at,
        replay_token=data.get("replay_token") if isinstance(data.get("replay_token"), str) else None,
        recording_started_at=_decode_timestamp(data.get("recording_started_at")),
        human_user_id=data.get("human_user_id") if isinstance(data.get("human_user_id"), str) else None,
        steered_by_another=data.get("steered_by_another") is True,
        reopen_url=data.get("reopen_url") if isinstance(data.get("reopen_url"), str) else None,
        restarting_until=_decode_timestamp(data.get("restarting_until")),
        computer=data.get("computer") is True,
    )


def _decode_timestamp(raw: Any) -> datetime | None:
    try:
        value = datetime.fromisoformat(raw) if isinstance(raw, str) and raw else None
    except ValueError:
        return None
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def demonstration_time_limit_reached(record: DemonstrationRecord, now: datetime | None = None) -> bool:
    started_at = record.recording_started_at
    return started_at is not None and (now or datetime.now(UTC)) - started_at >= timedelta(
        seconds=DEMONSTRATION_MAX_SECONDS
    )


def decode_demonstration_controls(raw: Any) -> list[dict[str, Any]]:
    try:
        data = json.loads(raw) if raw else []
    except (TypeError, ValueError):
        return []
    return [entry for entry in data if isinstance(entry, dict)] if isinstance(data, list) else []


def demonstration_owner_is_live(record: DemonstrationRecord, now: datetime | None = None) -> bool:
    if record.owner is None or record.owner_seen_at is None:
        return False
    return (now or datetime.now(UTC)) - record.owner_seen_at < timedelta(seconds=DEMONSTRATION_OWNER_LIVE_SECONDS)


def demonstration_holds_browser(record: DemonstrationRecord) -> bool:
    if record.status == "stopped":
        return record.restarting_until is not None and datetime.now(UTC) < record.restarting_until
    return record.status in {"recording", "stopping"} and demonstration_owner_is_live(record)


def demonstration_limit_reached(record: DemonstrationRecord) -> bool:
    return record.event_count >= DEMONSTRATION_MAX_EVENTS or record.value_chars >= DEMONSTRATION_MAX_VALUE_CHARS


def settle_abandoned_demonstration(record: DemonstrationRecord, now: datetime | None = None) -> bool:
    if record.status in {"recording", "stopping"} and not demonstration_owner_is_live(record, now):
        # A user stop whose owner died before the final drain may be missing buffered events, so replay must say so.
        if record.status == "recording" or record.stop_reason in {None, "stopped"}:
            record.stop_reason = "disconnected"
        record.status = "cancelled" if record.stop_reason == "cancelled" else "stopped"
        record.owner = None
        record.owner_seen_at = None
        return True
    if record.status != "replaying" or record.replay_started_at is None:
        return False
    if (now or datetime.now(UTC)) - record.replay_started_at < DEMONSTRATION_REPLAY_LEASE:
        return False
    record.status = "stopped"
    record.replay_started_at = None
    record.replay_token = None
    return True


async def load_demonstration_record(
    cache: BaseCache, organization_id: str, demonstration_id: str
) -> DemonstrationRecord | None:
    return decode_demonstration_record(await cache.get(demonstration_record_key(organization_id, demonstration_id)))


async def expire_demonstration_payload(
    cache: BaseCache, organization_id: str, demonstration_id: str, event_count: int, ttl: timedelta
) -> None:
    keys = [demonstration_event_key(organization_id, demonstration_id, seq) for seq in range(1, event_count + 1)]
    keys.append(demonstration_controls_key(organization_id, demonstration_id))
    values = await asyncio.gather(*(cache.get(key) for key in keys))
    await asyncio.gather(
        *(cache.set(key, value, ex=ttl) for key, value in zip(keys, values, strict=True) if value is not None)
    )


async def store_settled_demonstration(
    cache: BaseCache, organization_id: str, demonstration_id: str, record: DemonstrationRecord
) -> None:
    if not settle_abandoned_demonstration(record):
        return
    ttl = DEMONSTRATION_CANCELLED_TTL if record.status == "cancelled" else DEMONSTRATION_TTL
    await cache.set(
        demonstration_record_key(organization_id, demonstration_id), encode_demonstration_record(record), ex=ttl
    )
    if record.status == "cancelled":
        await expire_demonstration_payload(cache, organization_id, demonstration_id, record.event_count, ttl)


async def _cancel_indexed_demonstration(
    cache: BaseCache,
    *,
    organization_id: str,
    indexed_id: str,
    browser_session_id: str,
    authorize_replace: Callable[[DemonstrationRecord], Awaitable[None]] | None,
) -> tuple[str, int] | None:
    async with cache.get_lock(demonstration_lock_key(organization_id, indexed_id)):
        indexed = await load_demonstration_record(cache, organization_id, indexed_id)
        if indexed is not None and indexed.browser_session_id != browser_session_id:
            # It moved to another browser, and this browser's index still names it.
            indexed = None
        if indexed is not None and demonstration_holds_browser(indexed):
            raise DemonstrationRejection(HTTPStatus.CONFLICT, "Another demonstration is recording on this browser")
        if indexed is not None and indexed.status in {"recording", "stopping", "stopped"}:
            # Checked here, under both locks, so the record checked is the one cancelled, whatever its workflow.
            if authorize_replace is not None:
                await authorize_replace(indexed)
            indexed.status = "cancelled"
            indexed.owner = None
            indexed.owner_seen_at = None
            await cache.set(
                demonstration_record_key(organization_id, indexed_id),
                encode_demonstration_record(indexed),
                ex=DEMONSTRATION_CANCELLED_TTL,
            )
            return indexed_id, indexed.event_count
    return None


async def claim_demonstration_recording(
    cache: BaseCache,
    *,
    organization_id: str,
    workflow_permanent_id: str,
    browser_session_id: str,
    demonstration_id: str | None,
    insertion: dict[str, str | None] | None = None,
    human_user_id: str | None = None,
    computer: bool = False,
    authorize_replace: Callable[[DemonstrationRecord], Awaitable[None]] | None = None,
) -> DemonstrationClaim:
    try:
        await mark_user_ever_controlled(organization_id, browser_session_id)
    except Exception as exc:
        raise DemonstrationRejection(
            HTTPStatus.SERVICE_UNAVAILABLE, "Could not start recording on this browser. Try again."
        ) from exc
    browser_key = demonstration_browser_key(organization_id, browser_session_id)
    replaced: tuple[str, int] | None = None
    # A Redis lock stores its token under its own name, so it cannot share the index key it guards.
    async with cache.get_lock(f"{browser_key}:lock"):
        indexed_id = await cache.get(browser_key)
        if isinstance(indexed_id, bytes):
            indexed_id = indexed_id.decode()
        if demonstration_id is not None:
            if isinstance(indexed_id, str) and indexed_id and indexed_id != demonstration_id:
                async with cache.get_lock(demonstration_lock_key(organization_id, indexed_id)):
                    indexed = await load_demonstration_record(cache, organization_id, indexed_id)
                    if (
                        indexed is not None
                        and indexed.status in {"recording", "stopping"}
                        and demonstration_owner_is_live(indexed)
                    ):
                        raise DemonstrationRejection(
                            HTTPStatus.CONFLICT, "Another demonstration is recording on this browser"
                        )
                moving = await load_demonstration_record(cache, organization_id, demonstration_id)
                if (
                    moving is not None
                    and moving.computer
                    and moving.workflow_permanent_id == workflow_permanent_id
                    and moving.status in {"recording", "stopped"}
                    and not demonstration_owner_is_live(moving)
                    and not demonstration_limit_reached(moving)
                    and not demonstration_time_limit_reached(moving)
                    and moving.browser_session_id != browser_session_id
                ):
                    replaced = await _cancel_indexed_demonstration(
                        cache,
                        organization_id=organization_id,
                        indexed_id=indexed_id,
                        browser_session_id=browser_session_id,
                        authorize_replace=authorize_replace,
                    )
            async with cache.get_lock(demonstration_lock_key(organization_id, demonstration_id)):
                record = await load_demonstration_record(cache, organization_id, demonstration_id)
                if record is None or (
                    record.workflow_permanent_id != workflow_permanent_id
                    or (record.browser_session_id != browser_session_id and not record.computer)
                ):
                    raise DemonstrationRejection(HTTPStatus.NOT_FOUND, "Unknown demonstration")
                if record.status not in {"recording", "stopped"}:
                    raise DemonstrationRejection(HTTPStatus.CONFLICT, "Demonstration cannot be resumed")
                if demonstration_limit_reached(record):
                    raise DemonstrationRejection(HTTPStatus.CONFLICT, "Demonstration has reached the event limit")
                if demonstration_time_limit_reached(record):
                    raise DemonstrationRejection(HTTPStatus.CONFLICT, "Demonstration has reached its time limit")
                if demonstration_owner_is_live(record):
                    raise DemonstrationRejection(HTTPStatus.CONFLICT, "Demonstration is already recording")
                controls = decode_demonstration_controls(
                    await cache.get(demonstration_controls_key(organization_id, demonstration_id))
                )
                owner = secrets.token_urlsafe(24)
                record.browser_session_id = browser_session_id
                record.status = "recording"
                record.owner = owner
                record.owner_seen_at = datetime.now(UTC)
                record.stop_reason = None
                record.final_url = None
                reopen_url, record.reopen_url = record.reopen_url, None
                record.restarting_until = None
                # Someone else resuming the recording adds their own actions to the starter's demonstration.
                record.steered_by_another = record.steered_by_another or human_user_id != record.human_user_id
                await cache.set(
                    demonstration_record_key(organization_id, demonstration_id),
                    encode_demonstration_record(record),
                    ex=DEMONSTRATION_TTL,
                )
            await cache.set(browser_key, demonstration_id, ex=DEMONSTRATION_TTL)
            claim = DemonstrationClaim(
                demonstration_id=demonstration_id,
                owner=owner,
                resumed=True,
                control_cursor=len(controls),
                reopen_url=reopen_url,
                computer=record.computer,
            )
        else:
            if isinstance(indexed_id, str) and indexed_id:
                replaced = await _cancel_indexed_demonstration(
                    cache,
                    organization_id=organization_id,
                    indexed_id=indexed_id,
                    browser_session_id=browser_session_id,
                    authorize_replace=authorize_replace,
                )

            demonstration_id = secrets.token_urlsafe(24)
            owner = secrets.token_urlsafe(24)
            record = DemonstrationRecord(
                workflow_permanent_id=workflow_permanent_id,
                browser_session_id=browser_session_id,
                status="recording",
                event_count=0,
                owner=owner,
                owner_seen_at=datetime.now(UTC),
                final_url=None,
                insertion=insertion,
                recording_started_at=datetime.now(UTC),
                human_user_id=human_user_id,
                computer=computer,
            )
            await cache.set(demonstration_controls_key(organization_id, demonstration_id), "[]", ex=DEMONSTRATION_TTL)
            await cache.set(
                demonstration_record_key(organization_id, demonstration_id),
                encode_demonstration_record(record),
                ex=DEMONSTRATION_TTL,
            )
            await cache.set(browser_key, demonstration_id, ex=DEMONSTRATION_TTL)
            claim = DemonstrationClaim(
                demonstration_id=demonstration_id,
                owner=owner,
                resumed=False,
                control_cursor=0,
                computer=computer,
            )
    if claim.computer:
        await cache.set(
            demonstration_computer_key(organization_id, workflow_permanent_id, record.human_user_id),
            claim.demonstration_id,
            ex=DEMONSTRATION_TTL,
        )
    if replaced is not None:
        await expire_demonstration_payload(
            cache, organization_id, replaced[0], replaced[1], DEMONSTRATION_CANCELLED_TTL
        )
    return claim


async def move_demonstration_to_browser(
    cache: BaseCache,
    *,
    organization_id: str,
    demonstration_id: str,
    browser_session_id: str,
    reopen_url: str | None,
) -> None:
    browser_key = demonstration_browser_key(organization_id, browser_session_id)
    async with (
        cache.get_lock(f"{browser_key}:lock"),
        cache.get_lock(demonstration_lock_key(organization_id, demonstration_id)),
    ):
        if await cache.get(browser_key):
            raise DemonstrationRejection(HTTPStatus.CONFLICT, "Another demonstration is recording on this browser")
        record = await load_demonstration_record(cache, organization_id, demonstration_id)
        if record is None or record.status != "stopped":
            raise DemonstrationRejection(HTTPStatus.CONFLICT, "The recording is no longer stopped.")
        record.browser_session_id = browser_session_id
        record.reopen_url = reopen_url
        await cache.set(
            demonstration_record_key(organization_id, demonstration_id),
            encode_demonstration_record(record),
            ex=DEMONSTRATION_TTL,
        )
        await cache.set(browser_key, demonstration_id, ex=DEMONSTRATION_TTL)


async def wait_for_demonstration_stop(
    cache: BaseCache, organization_id: str, demonstration_id: str
) -> DemonstrationRecord | None:
    """The record once its recorder committed the stop, else None."""
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        record = await load_demonstration_record(cache, organization_id, demonstration_id)
        # A dead recorder never commits; Done's preflight settles the record instead of waiting here.
        if record is None or record.status != "stopping" or not demonstration_owner_is_live(record):
            break
        await asyncio.sleep(0.1)
    return record if record is not None and record.status == "stopped" else None


async def append_demonstration_control(
    cache: BaseCache,
    *,
    organization_id: str,
    request: EmberDemonstrationControlRequest,
    file_id: str | None = None,
    requester_user_id: str | None = None,
    restarting: bool = False,
) -> int:
    record_key = demonstration_record_key(organization_id, request.demonstration_id)
    controls_key = demonstration_controls_key(organization_id, request.demonstration_id)
    async with cache.get_lock(demonstration_lock_key(organization_id, request.demonstration_id)):
        record = decode_demonstration_record(await cache.get(record_key))
        if record is None:
            raise DemonstrationRejection(HTTPStatus.NOT_FOUND, "Unknown demonstration")
        if record.status not in {"recording", "stopping", "stopped"}:
            raise DemonstrationRejection(HTTPStatus.CONFLICT, "Demonstration has ended")
        # A stopping recorder may already have drained its controls, so an upload or note queued now would never run.
        if (file_id is not None or request.action in {"note", "desktop"}) and record.status != "recording":
            raise DemonstrationRejection(HTTPStatus.CONFLICT, "Demonstration is not recording")
        if request.action == "stop":
            recording = record.status == "recording"
            if recording:
                record.status = "stopping"
                record.stop_reason = request.stop_reason or "stopped"
            if restarting:
                record.restarting_until = datetime.now(UTC) + DEMONSTRATION_RESTART_LEASE
            if recording or restarting:
                await cache.set(record_key, encode_demonstration_record(record), ex=DEMONSTRATION_TTL)
            return 0
        if request.action == "cancel":
            if demonstration_owner_is_live(record):
                # The recorder commits the terminal state itself, so a stream dropped with the cancel still discards.
                record.status = "stopping"
                record.stop_reason = "cancelled"
                await cache.set(record_key, encode_demonstration_record(record), ex=DEMONSTRATION_TTL)
                return 0
            record.status = "cancelled"
            record.stop_reason = "cancelled"
            record.owner = None
            record.owner_seen_at = None
            await cache.set(record_key, encode_demonstration_record(record), ex=DEMONSTRATION_CANCELLED_TTL)
            discarded_events = record.event_count
        else:
            controls = decode_demonstration_controls(await cache.get(controls_key))
            budget_kind = request.action if request.action in {"note", "desktop"} else "browser"
            same_kind = sum(
                (entry.get("action") if entry.get("action") in {"note", "desktop"} else "browser") == budget_kind
                for entry in controls
            )
            budget = {
                "note": DEMONSTRATION_MAX_NOTE_CONTROLS,
                "desktop": DEMONSTRATION_MAX_DESKTOP_CONTROLS,
            }.get(budget_kind, DEMONSTRATION_MAX_CONTROLS)
            if same_kind >= budget:
                if budget_kind == "desktop":
                    await _queue_desktop_overflow(cache, controls_key, controls, request)
                raise DemonstrationRejection(
                    HTTPStatus.CONFLICT,
                    {
                        "note": "Too many notes for this demonstration",
                        "desktop": "Too many computer steps for this demonstration",
                    }.get(budget_kind, "Too many browser controls for this demonstration"),
                )
            seq = len(controls) + 1
            entry = {"seq": seq, **request.model_dump(exclude_none=True, exclude={"demonstration_id"})}
            if file_id is not None:
                entry["file_id"] = file_id
            if request.action == "desktop":
                # Each desktop control can carry many steps, so the steps themselves are bounded like events.
                queued_steps = sum(len(c.get("steps") or []) for c in controls if c.get("action") == "desktop")
                if queued_steps + len(request.steps or []) > DEMONSTRATION_MAX_EVENTS:
                    await _queue_desktop_overflow(cache, controls_key, controls, request)
                    raise DemonstrationRejection(HTTPStatus.CONFLICT, "Too many computer steps for this demonstration")
            controls.append(entry)
            # The flag goes first, so a control that is queued is never missing it.
            if requester_user_id != record.human_user_id and not record.steered_by_another:
                record.steered_by_another = True
                await cache.set(record_key, encode_demonstration_record(record), ex=DEMONSTRATION_TTL)
            await cache.set(controls_key, json.dumps(controls, separators=(",", ":")), ex=DEMONSTRATION_TTL)
            return seq
    await expire_demonstration_payload(
        cache, organization_id, request.demonstration_id, discarded_events, DEMONSTRATION_CANCELLED_TTL
    )
    return 0


async def _queue_desktop_overflow(
    cache: BaseCache, controls_key: str, controls: list[dict[str, Any]], request: EmberDemonstrationControlRequest
) -> None:
    # The steps refused here are lost, so one gap step past the budget keeps their place in the replay.
    if any(entry.get("overflow") for entry in controls):
        return
    ts = request.steps[0].ts if request.steps else time.time() * 1000
    controls.append(
        {
            "seq": len(controls) + 1,
            "action": "desktop",
            "overflow": True,
            "steps": [{"ts": ts, "action": "gap", "app": "this Mac"}],
        }
    )
    await cache.set(controls_key, json.dumps(controls, separators=(",", ":")), ex=DEMONSTRATION_TTL)


async def active_demonstration(
    cache: BaseCache,
    *,
    organization_id: str,
    workflow_permanent_id: str,
    browser_session_id: str,
) -> tuple[str, DemonstrationRecord] | None:
    demonstration_id = await cache.get(demonstration_browser_key(organization_id, browser_session_id))
    if isinstance(demonstration_id, bytes):
        demonstration_id = demonstration_id.decode()
    if not isinstance(demonstration_id, str) or not demonstration_id:
        return None
    record_key = demonstration_record_key(organization_id, demonstration_id)
    async with cache.get_lock(demonstration_lock_key(organization_id, demonstration_id)):
        record = decode_demonstration_record(await cache.get(record_key))
        if record is not None:
            await store_settled_demonstration(cache, organization_id, demonstration_id, record)
    if (
        record is None
        or record.workflow_permanent_id != workflow_permanent_id
        or record.browser_session_id != browser_session_id
        or record.status not in {"recording", "stopping", "stopped"}
    ):
        return None
    return demonstration_id, record


async def unfinished_computer_demonstration(
    cache: BaseCache,
    *,
    organization_id: str,
    workflow_permanent_id: str,
    human_user_id: str | None,
) -> tuple[str, DemonstrationRecord] | None:
    """The person's own computer recording, whose browser may be gone by now."""
    demonstration_id = await cache.get(
        demonstration_computer_key(organization_id, workflow_permanent_id, human_user_id)
    )
    if isinstance(demonstration_id, bytes):
        demonstration_id = demonstration_id.decode()
    if not isinstance(demonstration_id, str) or not demonstration_id:
        return None
    async with cache.get_lock(demonstration_lock_key(organization_id, demonstration_id)):
        record = await load_demonstration_record(cache, organization_id, demonstration_id)
        if record is not None:
            await store_settled_demonstration(cache, organization_id, demonstration_id, record)
    if record is None or record.status not in {"recording", "stopping", "stopped"}:
        return None
    return demonstration_id, record


async def validate_demonstration_for_replay(
    cache: BaseCache,
    *,
    organization_id: str,
    workflow_permanent_id: str,
    demonstration_id: str,
) -> DemonstrationRecord:
    record_key = demonstration_record_key(organization_id, demonstration_id)
    async with cache.get_lock(demonstration_lock_key(organization_id, demonstration_id)):
        record = decode_demonstration_record(await cache.get(record_key))
        if record is None or record.workflow_permanent_id != workflow_permanent_id:
            raise DemonstrationRejection(HTTPStatus.NOT_FOUND, "Unknown demonstration")
        await store_settled_demonstration(cache, organization_id, demonstration_id, record)
        if record.status in {"recording", "stopping"}:
            raise DemonstrationRejection(HTTPStatus.CONFLICT, "Demonstration is still recording")
        if record.status != "stopped":
            raise DemonstrationRejection(HTTPStatus.CONFLICT, "Demonstration has already ended")
        return record


async def demonstration_action_labels(
    cache: BaseCache, organization_id: str, demonstration_id: str, event_count: int
) -> list[str]:
    labels: list[str] = []
    events = await asyncio.gather(
        *(
            cache.get(demonstration_event_key(organization_id, demonstration_id, seq))
            for seq in range(1, event_count + 1)
        )
    )
    for raw in events:
        try:
            event = json.loads(raw)
        except (TypeError, ValueError):
            continue
        # Notes are only screened at replay, so a reloaded card does not show their unscreened text.
        if isinstance(event, dict) and event.get("kind") == "note":
            labels.append("Note")
            continue
        if isinstance(event, dict) and event.get("kind") == "type":
            packet = event.get("packet")
            role_name = packet.get("role_name") if isinstance(packet, dict) else None
            accessible_name = role_name.get("accessible_name") if isinstance(role_name, dict) else None
            target = safe_label(accessible_name) or safe_label(str(event.get("selector") or "field"))
            labels.append(f'Type into "{target}"'[:60])
            continue
        label = event.get("label") if isinstance(event, dict) else None
        if isinstance(label, str) and label:
            labels.append(label)
    return labels


async def demonstration_file_ids(
    cache: BaseCache, organization_id: str, demonstration_id: str, event_count: int
) -> list[str]:
    events = await asyncio.gather(
        *(
            cache.get(demonstration_event_key(organization_id, demonstration_id, seq))
            for seq in range(1, event_count + 1)
        )
    )
    file_ids: list[str] = []
    for raw in events:
        try:
            event = json.loads(raw)
        except (TypeError, ValueError):
            continue
        if isinstance(event, dict) and event.get("kind") == "upload" and isinstance(event.get("file_id"), str):
            file_ids.append(event["file_id"])
    return file_ids


class DemonstrationRecorder:
    def __init__(
        self,
        *,
        cache: BaseCache,
        organization_id: str,
        workflow_permanent_id: str,
        browser_session_id: str,
        claim: DemonstrationClaim,
        stream: EventSourceStream,
        api_key: str | None = None,
        authoring_capability: AuthoringCapability = ALL_BLOCK_FAMILIES,
    ) -> None:
        self.cache = cache
        self.organization_id = organization_id
        self.workflow_permanent_id = workflow_permanent_id
        self.browser_session_id = browser_session_id
        self.demonstration_id = claim.demonstration_id
        self.owner = claim.owner
        self.resumed = claim.resumed
        self.control_cursor = claim.control_cursor
        self.reopen_url = claim.reopen_url
        self.computer = claim.computer
        self.browser_lost_at: float | None = None
        self.browser_gap_recorded = False
        self.stream = stream
        self.tap: PageTap | None = None
        self.page: Page | None = None
        self.event_page: Page | None = None
        self.known_pages: list[Page] = []
        self.sensitive_count = 0
        self.event_limit_reached = False
        self.credential_filled_selectors: set[str] = set()
        self.sensitive_field_frames: dict[str, dict[str, Any]] = {}
        # The page keeps running while a request is open, so later choosers wait their turn.
        self.file_requests: list[dict[str, Any]] = []
        self.intercepting_file_chooser = False
        self.started_at = time.monotonic()
        self.recording_ctx = EmberContext(
            organization_id=organization_id,
            workflow_id="",
            workflow_permanent_id=workflow_permanent_id,
            workflow_yaml=None,
            browser_session_id=browser_session_id,
            stream=_NoopStream(),
            request_policy=RequestPolicy(),
            api_key=api_key,
        )
        self.recording_ctx.authoring_capability = authoring_capability

    async def run(self) -> None:
        record = await load_demonstration_record(self.cache, self.organization_id, self.demonstration_id)
        action_count = record.event_count if record is not None else 0
        LOG.info("ember_demonstration_started", resumed=self.resumed)
        reason: DemonstrationStopReason = "browser_gone"
        next_refresh = time.monotonic() + DEMONSTRATION_OWNER_REFRESH_SECONDS
        try:
            try:
                browser_context = await self._attach_browser()
            except Exception:
                if not self.computer:
                    raise
                LOG.warning("ember_demonstration_browser_attach_failed", exc_info=True)
                browser_context = None
                self.page = self.event_page = None
            if browser_context is None and not self.computer:
                return
            await self.stream.send(
                {
                    "type": "demonstration_started",
                    "demonstration_id": self.demonstration_id,
                    "browser_session_id": self.browser_session_id,
                    "action_count": action_count,
                    "resumed": self.resumed,
                    "can_fill_credentials": self.recording_ctx.authoring_capability.code_blocks,
                    "can_record_desktop": self.recording_ctx.authoring_capability.desktop_machines,
                }
            )
            if self.reopen_url:
                await self._run_control_with_owner_heartbeat(self._navigate({"url": self.reopen_url, "reopened": True}))
            while True:
                record = await load_demonstration_record(self.cache, self.organization_id, self.demonstration_id)
                if record is None or record.owner != self.owner:
                    reason = (
                        record.stop_reason if record is not None and record.stop_reason is not None else "cancelled"
                    )
                    break
                if record.status in {"stopping", "stopped"}:
                    reason = await self._run_controls() or record.stop_reason or "stopped"
                    await self._record_browser_gap()
                    break
                if record.status == "consumed":
                    reason = "consumed"
                    break
                if record.status == "cancelled":
                    reason = "cancelled"
                    break
                if await self.stream.is_disconnected():
                    reason = record.stop_reason or "disconnected"
                    break
                working_pages = (
                    [page for page in browser_context.pages if not page.is_closed()] if browser_context else []
                )
                if self.page is None or self.page.is_closed():
                    self.page = working_pages[-1] if working_pages else None
                if self.page is None and not self.computer:
                    reason = "browser_gone"
                    break
                if demonstration_time_limit_reached(record):
                    reason = "time_limit"
                    break
                if self.page is not None:
                    self.browser_lost_at = None
                    self.browser_gap_recorded = False
                elif self.browser_lost_at is None:
                    # What the closed page last reported comes before the gap.
                    if (stop_reason := await self._drain_tap()) is not None:
                        reason = stop_reason
                        break
                    self.browser_lost_at = time.time() * 1000
                await self._record_browser_gap()
                # A note is posted when the user starts a click, so one queued by now precedes the clicks drained next.
                # Desktop steps arrive a moment after they happen, so they too go before the browser events drained now.
                controls = await self._load_controls()
                await self._run_controls(controls, notes_only=True)
                stop_reason = await self._drain_tap()
                if stop_reason is not None:
                    reason = stop_reason
                    break
                stop_reason = await self._run_controls(controls)
                if stop_reason is not None:
                    reason = stop_reason
                    break
                if time.monotonic() >= next_refresh:
                    await self._refresh_owner()
                    next_refresh = time.monotonic() + DEMONSTRATION_OWNER_REFRESH_SECONDS
                await asyncio.sleep(DEMONSTRATION_POLL_SECONDS)
        finally:
            # A credential fill can mint a browser into this context, and no turn finally ends its renewal.
            end_minted_browser_renewals(self.recording_ctx)
            await finish_shielded(self._stop(reason))

    async def _attach_browser(self) -> BrowserContext | None:
        browser_state = await resolve_persistent_browser_state(
            session_id=self.browser_session_id,
            organization_id=self.organization_id,
        )
        # A computer recording starts at once, because its steps don't come from the browser.
        if browser_state is None and not self.computer and await self._wait_for_browser_launch():
            browser_state = await resolve_persistent_browser_state(
                session_id=self.browser_session_id,
                organization_id=self.organization_id,
            )
        if browser_state is None or browser_state.browser_context is None:
            return None
        record_attached_browser_driver(self.recording_ctx, self.browser_session_id, browser_state)
        browser_context = browser_state.browser_context
        pages = list(browser_context.pages)
        self.page = await browser_state.get_working_page(prune_excess_pages=False)
        if self.page is None and pages:
            self.page = pages[-1]
        self.event_page = self.page
        self.known_pages = list(pages)
        self.tap = PageTap(browser_context, max_events=DEMONSTRATION_MAX_EVENTS)
        await self.tap.start(pages)
        try:
            await self.tap.set_intercept_file_chooser_dialog(True)
            self.intercepting_file_chooser = True
        except Exception:
            LOG.warning("ember_demonstration_file_chooser_intercept_failed", exc_info=True)
        return browser_context

    async def _wait_for_browser_launch(self) -> bool:
        # The manager owns the startup bound (ADR-0032), so a browser it is still launching is not gone.
        launch = asyncio.ensure_future(
            app.PERSISTENT_SESSIONS_MANAGER.wait_for_browser_launch(self.browser_session_id, self.organization_id)
        )
        try:
            while not launch.done():
                if await self.stream.is_disconnected():
                    return False
                await self._refresh_owner()
                await asyncio.wait({launch}, timeout=DEMONSTRATION_OWNER_REFRESH_SECONDS)
            return await launch
        finally:
            launch.cancel()

    async def _append_event(self, event: dict[str, Any], *, reserve: int = 0) -> int | None:
        record_key = demonstration_record_key(self.organization_id, self.demonstration_id)
        async with self.cache.get_lock(demonstration_lock_key(self.organization_id, self.demonstration_id)):
            record = decode_demonstration_record(await self.cache.get(record_key))
            if record is None or record.owner != self.owner or record.status not in {"recording", "stopping"}:
                return None
            # `reserve` holds back slots for the events this one introduces, so they stop together.
            if demonstration_limit_reached(record) or record.event_count + reserve >= DEMONSTRATION_MAX_EVENTS:
                self.event_limit_reached = True
                if record.status == "recording":
                    record.status = "stopping"
                    record.stop_reason = "event_limit"
                    await self.cache.set(record_key, encode_demonstration_record(record), ex=DEMONSTRATION_TTL)
                return None
            seq = record.event_count + 1
            stored = {"seq": seq, **event}
            await self.cache.set(
                demonstration_event_key(self.organization_id, self.demonstration_id, seq),
                json.dumps(stored, separators=(",", ":")),
                ex=DEMONSTRATION_TTL,
            )
            record.event_count = seq
            value = event.get("value")
            record.value_chars += len(value) if isinstance(value, str) else 0
            if demonstration_limit_reached(record):
                self.event_limit_reached = True
                if record.status == "recording":
                    record.status = "stopping"
                    record.stop_reason = "event_limit"
            await self.cache.set(record_key, encode_demonstration_record(record), ex=DEMONSTRATION_TTL)
            return seq

    async def _drain_tap(self) -> DemonstrationStopReason | None:
        if self.tap is None:
            return None
        for event in self.tap.drain_events():
            await self._record_tap_event(event)
            if self.event_limit_reached:
                return "event_limit"
        return "event_limit" if self.tap.event_limit_reached else None

    async def _record_tap_event(self, event: TapEvent) -> None:
        # A page can focus a field on its own in a tab the user is not in; that is not a tab switch.
        if event.payload.get("unprompted") and event.page is not self.event_page:
            return
        if event.page is not self.event_page:
            if self.event_page is not None:
                await self._record_tab_switch(event.page, _tab_event_url(event))
                if self.event_limit_reached:
                    return
            self.event_page = event.page
        self.page = event.page
        payload = event.payload
        frame: dict[str, Any] = {"is_main": event.is_main_frame, "name": event.frame_name}
        if not event.is_main_frame:
            path = await self.tap.frame_path(event) if self.tap is not None else None
            if path is None or len(path) > 1:
                LOG.info("ember_demonstration_nested_frame_unsupported")
                await self._record_gap_event(event, frame, "nested_frame")
                return
            frame["path"] = path
        kind = payload.get("kind")
        selector = payload.get("selector")
        if kind == "file_click":
            # With interception on, the chooser this click opens arrives as its own file_chooser event.
            if not self.intercepting_file_chooser:
                await self._record_gap_event(event, frame, "file_chooser")
            return
        if kind == "file_chooser":
            await self._request_file(event, frame)
            return
        if kind == "click_navigation_unconfirmed":
            await self._record_gap_event(event, frame, "click_navigation_unconfirmed", label="Click not recorded")
            return
        if kind == "secret_focus":
            field = payload.get("field")
            if isinstance(selector, str):
                self.sensitive_field_frames[selector] = frame
            await self.stream.send(
                {
                    "type": "demonstration_sensitive_field",
                    "field": field if field in {"password", "totp", "other"} else "other",
                    "selector": selector if isinstance(selector, str) else "",
                    "url": redact_raw_secrets_for_prompt(
                        safe_admitted_url(str(payload.get("url") or event.page.url or ""))
                    ),
                }
            )
            return
        event_kind = "secret" if kind in {"secret", "secret_select"} else kind
        # skyvern_drag acts in page space on the top document, so a drag inside a frame cannot be replayed.
        if kind == "freeform_drag" or (kind == "drag" and not event.is_main_frame):
            await self._record_gap_event(event, frame, "freeform_drag", label="Drag not recorded")
            return
        if kind == "reveal_check_skipped":
            await self._record_gap_event(event, frame, "reveal_check_skipped", label="Reveal check skipped")
            return
        if kind == "reveal_gap":
            await self._record_gap_event(event, frame, "reveal_unattributed", label="Reveal not attributed")
            return
        if event_kind not in {"click", "type", "select", "key", "navigate", "secret", "drag", "hover"}:
            await self._record_gap_event(event, frame, f"unsupported_event:{kind or 'unknown'}")
            return
        source_url = str(payload.get("url") or "") if event.is_main_frame else str(event.page.url or "")
        if event_kind == "navigate":
            if not event.is_main_frame:
                await self._record_gap_event(event, frame, "frame_navigation")
                return
            source_url = str(payload.get("source_url") or "")
        stored: dict[str, Any] = {
            "ts": payload.get("ts"),
            "kind": event_kind,
            "source_url": source_url,
            "frame": frame,
        }
        for key in (
            "selector",
            "packet",
            "target_selector",
            "target_packet",
            "value",
            "key",
            "url",
            "field",
            "field_label",
            "label",
        ):
            value = payload.get(key)
            if value is not None and not (event_kind == "secret" and key == "value"):
                stored[key] = value
        if event_kind == "secret":
            if isinstance(selector, str) and selector in self.credential_filled_selectors:
                return
            self.sensitive_count += 1
            if kind == "secret_select":
                stored["control"] = "select"
                stored["label"] = "Select a sensitive option"
            else:
                field_name = {"password": "password", "totp": "one-time code"}.get(
                    str(stored.get("field")), "sensitive field"
                )
                stored["label"] = f"Fill {field_name} (value not recorded)"
            seq = await self._append_event(stored)
            if seq is not None:
                await self.stream.send(
                    {
                        "type": "demonstration_action",
                        "seq": seq,
                        "label": stored["label"],
                        "tool_name": "select_option" if kind == "secret_select" else "type_text",
                    }
                )
            return
        label = _event_label(stored)
        stored["label"] = label
        seq = await self._append_event(stored)
        if seq is not None:
            await self.stream.send(
                {
                    "type": "demonstration_action",
                    "seq": seq,
                    "label": label,
                    "tool_name": {
                        "click": "click",
                        "type": "type_text",
                        "select": "select_option",
                        "key": "press_key",
                        "navigate": "navigate_browser",
                        "drag": "drag",
                        "hover": "hover",
                    }[event_kind],
                }
            )

    async def _record_tab_switch(self, page: Page, url: str) -> None:
        previous = self.event_page
        pages = list(page.context.pages)
        stored: dict[str, Any] = {
            "kind": "tab_switch",
            "url": url,
            # A popup that closed before its events drained has no index left, but the switch still happened.
            "index": pages.index(page) if page in pages else None,
            "new_tab": not any(known is page for known in self.known_pages),
            "source_url": str(previous.url or "") if previous is not None else "",
            "frame": {"is_main": True, "name": ""},
        }
        self.known_pages.append(page)
        stored["label"] = _event_label(stored)
        seq = await self._append_event(stored, reserve=1)
        if seq is not None:
            await self.stream.send(
                {
                    "type": "demonstration_action",
                    "seq": seq,
                    "label": stored["label"],
                    "tool_name": "skyvern_tab_switch",
                }
            )

    async def _request_file(self, event: TapEvent, frame: dict[str, Any]) -> None:
        described = await self.tap.call_on_file_input(event, _DESCRIBE_FILE_INPUT) if self.tap is not None else None
        if (
            not isinstance(described, dict)
            or not isinstance(described.get("selector"), str)
            or not described["selector"]
        ):
            await self._record_gap_event(event, frame, "file_chooser")
            return
        selector = described["selector"]
        field_label = safe_label(described.get("label")) or "file input"
        self.file_requests.append({"event": event, "frame": frame, "selector": selector, "field_label": field_label})
        if len(self.file_requests) == 1:
            await self.stream.send({"type": "demonstration_file_requested", "label": field_label})

    async def _record_gap_event(
        self, event: TapEvent, frame: dict[str, Any], reason: str, label: str = "Step not recorded"
    ) -> None:
        stored = {
            "ts": event.payload.get("ts"),
            "kind": "gap",
            "reason": reason,
            "source_url": (str(event.payload.get("url") or "") if event.is_main_frame else str(event.page.url or "")),
            "frame": frame,
            "label": label,
        }
        seq = await self._append_event(stored)
        if seq is not None:
            await self.stream.send(
                {"type": "demonstration_action", "seq": seq, "label": stored["label"], "tool_name": "gap"}
            )

    async def _record_browser_gap(self) -> None:
        if self.browser_lost_at is None or self.browser_gap_recorded:
            return
        record = await load_demonstration_record(self.cache, self.organization_id, self.demonstration_id)
        # A gap alone is no demonstration, so it waits for a step; its time still places it before that step.
        if record is None or record.event_count == 0:
            return
        self.browser_gap_recorded = True
        label = "Browser steps not recorded"
        seq = await self._append_event(
            {
                "ts": self.browser_lost_at,
                "kind": "gap",
                "reason": "browser_closed",
                "source_url": "",
                "frame": {"is_main": True, "name": ""},
                "label": label,
            }
        )
        if seq is not None:
            await self.stream.send({"type": "demonstration_action", "seq": seq, "label": label, "tool_name": "gap"})

    async def _load_controls(self) -> list[dict[str, Any]]:
        return decode_demonstration_controls(
            await self.cache.get(demonstration_controls_key(self.organization_id, self.demonstration_id))
        )

    async def _run_controls(
        self, controls: list[dict[str, Any]] | None = None, *, notes_only: bool = False
    ) -> DemonstrationStopReason | None:
        if controls is None:
            controls = await self._load_controls()
        for entry in controls[self.control_cursor :]:
            action = entry.get("action")
            if notes_only and action not in {"note", "desktop"}:
                break
            self.control_cursor += 1
            if action == "cancel":
                return "cancelled"
            if action == "navigate":
                await self._run_control_with_owner_heartbeat(self._navigate(entry))
            elif action == "fill_credential":
                await self._run_control_with_owner_heartbeat(self._fill_credential(entry))
            elif action == "upload_file":
                await self._run_control_with_owner_heartbeat(self._upload_file(entry))
            elif action == "note":
                await self._note(entry)
            elif action == "desktop":
                await self._desktop(entry)
        return None

    async def _desktop(self, entry: dict[str, Any]) -> None:
        steps = entry.get("steps")
        if not isinstance(steps, list) or not self.recording_ctx.authoring_capability.desktop_machines:
            return
        for step in steps:
            if not isinstance(step, dict) or not isinstance(step.get("app"), str):
                continue
            event = desktop_event(step)
            seq = await self._append_event(event)
            if seq is None:
                return
            await self.stream.send(
                {"type": "demonstration_action", "seq": seq, "label": event["label"], "tool_name": "computer_use"}
            )

    async def _run_control_with_owner_heartbeat(self, control: Awaitable[None]) -> None:
        owner_heartbeat = asyncio.create_task(self._owner_heartbeat())
        try:
            await control
        finally:
            owner_heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await owner_heartbeat

    async def _owner_heartbeat(self) -> None:
        while True:
            await self._refresh_owner()
            await asyncio.sleep(DEMONSTRATION_OWNER_REFRESH_SECONDS)

    async def _navigate(self, entry: dict[str, Any]) -> None:
        url = entry.get("url")
        if not isinstance(url, str) or self.page is None:
            return
        try:
            validated_url = await asyncio.to_thread(validate_fetch_url, url)
        except BlockedHost:
            # Same rule as skyvern_navigate for a cloud session: localhost only in local development.
            if not (settings.ENV == "local" and is_localhost_url(url)):
                await self._notice("That URL cannot be opened.", level="error")
                return
            validated_url = url
        except SkyvernHTTPException:
            await self._notice("That URL cannot be opened.", level="error")
            return
        source_url = str(self.page.url or "")
        if self.tap is not None:
            self.tap.begin_control_navigation()
        try:
            await self.page.goto(validated_url)
        except PlaywrightError:
            await self._notice("The page could not be opened.", level="error")
            return
        finally:
            if self.tap is not None:
                self.tap.end_control_navigation()
        event = {
            "ts": datetime.now(UTC).timestamp() * 1000,
            "kind": "navigate",
            "url": url,
            "source_url": source_url,
            "frame": {"is_main": True, "name": ""},
        }
        if entry.get("reopened"):
            event["reopened"] = True
        event["label"] = _event_label(event)
        seq = await self._append_event(event)
        if seq is not None:
            await self.stream.send(
                {
                    "type": "demonstration_action",
                    "seq": seq,
                    "label": event["label"],
                    "tool_name": "navigate_browser",
                }
            )

    async def _fill_credential(self, entry: dict[str, Any]) -> None:
        credential_id = entry.get("credential_id")
        selector = entry.get("selector")
        field = entry.get("field")
        if (
            not isinstance(credential_id, str)
            or not isinstance(selector, str)
            or field not in {"password", "totp"}
            or self.page is None
        ):
            return
        credentials = await load_credentials(self.organization_id, credential_ids=[credential_id])
        if not credentials:
            await self._notice("The saved credential is no longer available.", level="error")
            return
        credential = credentials[0]
        policy = self.recording_ctx.request_policy
        if not isinstance(policy, RequestPolicy):
            return
        source_url = str(self.page.url or "")
        policy.credential_ask_login_page_urls = [credential.tested_url or source_url]
        apply_connected_credential_to_policy(self.recording_ctx, policy, credential)
        before = len(self.recording_ctx.scout_trajectory)
        frame = self.sensitive_field_frames.get(selector, {"is_main": True, "name": ""})
        frame_path = frame.get("path") or [None]
        self.credential_filled_selectors.add(selector)
        try:
            result = await fill_credential_field(
                self.recording_ctx, selector, credential_id, field, frame=frame_path[0]
            )
        finally:
            if self.tap is not None:
                with contextlib.suppress(Exception):
                    await self.tap.flush()
                    await self._drain_tap()
            self.credential_filled_selectors.discard(selector)
        scrubbed = scrub_secrets_from_structure(self.recording_ctx, result)
        if not isinstance(scrubbed, dict) or scrubbed.get("ok") is not True:
            LOG.info(
                "ember_demonstration_credential_fill_failed",
                field=field,
                in_frame=not frame.get("is_main"),
                error=scrubbed.get("error") if isinstance(scrubbed, dict) else None,
            )
            await self._notice("The saved credential could not be filled.", level="error")
            return
        scout_fact: ScoutedInteraction | None = None
        if len(self.recording_ctx.scout_trajectory) > before:
            scout_fact = cast(ScoutedInteraction, dict(self.recording_ctx.scout_trajectory[-1]))
            scout_fact["actor"] = "user"
        event: dict[str, Any] = {
            "ts": datetime.now(UTC).timestamp() * 1000,
            "kind": "credential_fill",
            "selector": selector,
            "source_url": source_url,
            "frame": frame,
            "credential_id": credential_id,
            "credential_name": credential.name,
            "field": field,
            "result": scrubbed,
            "label": f'Fill {field} from "{safe_label(credential.name)}"'[:60],
        }
        if scout_fact is not None:
            event["scout_fact"] = scout_fact
        seq = await self._append_event(event)
        if seq is not None:
            await self.stream.send(
                {
                    "type": "demonstration_action",
                    "seq": seq,
                    "label": event["label"],
                    "tool_name": "fill_credential_field",
                }
            )

    async def _note(self, entry: dict[str, Any]) -> None:
        text = entry.get("text")
        if not isinstance(text, str) or not text.strip():
            return
        text = text.strip()
        seq: int | None
        extended = await self._extend_last_note(text)
        if extended is not None:
            seq, label = extended
        else:
            label = note_label(text)
            event = {"ts": datetime.now(UTC).timestamp() * 1000, "kind": "note", "value": text, "label": label}
            seq = await self._append_event(event)
        if seq is not None:
            await self.stream.send({"type": "demonstration_action", "seq": seq, "label": label, "tool_name": "note"})

    async def _extend_last_note(self, text: str) -> tuple[int, str] | None:
        record_key = demonstration_record_key(self.organization_id, self.demonstration_id)
        async with self.cache.get_lock(demonstration_lock_key(self.organization_id, self.demonstration_id)):
            record = decode_demonstration_record(await self.cache.get(record_key))
            # A record this recorder can no longer write falls through to _append_event, which refuses it.
            if (
                record is None
                or record.event_count < 1
                or record.owner != self.owner
                or record.status not in {"recording", "stopping"}
                or demonstration_limit_reached(record)
            ):
                return None
            event_key = demonstration_event_key(self.organization_id, self.demonstration_id, record.event_count)
            raw = await self.cache.get(event_key)
            try:
                last = json.loads(raw) if raw is not None else None
            except (TypeError, ValueError):
                return None
            if not isinstance(last, dict) or last.get("kind") != "note" or not isinstance(last.get("value"), str):
                return None
            if len(last["value"]) + 1 + len(text) > DEMONSTRATION_MAX_MERGED_NOTE_CHARS:
                return None
            last["value"] = f"{last['value']}\n{text}"
            last["label"] = note_label(last["value"])
            await self.cache.set(event_key, json.dumps(last, separators=(",", ":")), ex=DEMONSTRATION_TTL)
            record.value_chars += len(text) + 1
            if demonstration_limit_reached(record):
                self.event_limit_reached = True
                if record.status == "recording":
                    record.status = "stopping"
                    record.stop_reason = "event_limit"
            await self.cache.set(record_key, encode_demonstration_record(record), ex=DEMONSTRATION_TTL)
            return (record.event_count, last["label"])

    async def _upload_file(self, entry: dict[str, Any]) -> None:
        file_id = entry.get("file_id")
        if not self.file_requests or self.tap is None:
            if isinstance(file_id, str):
                await self._discard_upload(file_id)
            await self._notice("The page is no longer waiting for a file.", level="error")
            return
        request = self.file_requests[0]
        tap_event: TapEvent = request["event"]
        field_label = request["field_label"]
        event = _skipped_upload_event(request)
        if isinstance(file_id, str):
            uploaded = None
            data: bytes | None = None
            try:
                uploaded = await app.DATABASE.uploaded_files.get_uploaded_file(
                    file_id=file_id, organization_id=self.organization_id
                )
                if uploaded is not None:
                    data = await app.STORAGE.download_managed_file(uploaded.storage_uri, self.organization_id)
            except Exception:
                # A failed read is the same outcome as a failed attach: the request stays open for a retry.
                LOG.warning("ember_demonstration_upload_read_failed", exc_info=True)
            attached = (
                uploaded is not None
                and data is not None
                and await self.tap.call_on_file_input(
                    tap_event,
                    _ATTACH_FILE,
                    uploaded.filename,
                    mimetypes.guess_type(uploaded.filename)[0] or "application/octet-stream",
                    base64.b64encode(data).decode(),
                )
                == 1
            )
            if not attached or uploaded is None or data is None:
                await self._discard_upload(file_id)
                await self._notice("The file could not be attached to the page.", level="error")
                return
            event.update(
                file_id=file_id,
                filename=uploaded.filename,
                size_bytes=len(data),
                label=f'Upload file to "{field_label}"'[:60],
            )
        seq = await self._append_event(event)
        if seq is not None:
            await self.stream.send(
                {
                    "type": "demonstration_action",
                    "seq": seq,
                    "label": event["label"],
                    "tool_name": "upload_attached_file",
                    **({"file_id": event["file_id"], "filename": event["filename"]} if "file_id" in event else {}),
                }
            )
        self.file_requests.pop(0)
        if self.file_requests:
            await self.stream.send(
                {"type": "demonstration_file_requested", "label": self.file_requests[0]["field_label"]}
            )

    async def _discard_upload(self, file_id: str) -> None:
        # The file was stored only for this attach, so nothing else references it once the attach is off.
        try:
            await uploaded_file_service.delete_uploaded_file(file_id=file_id, organization_id=self.organization_id)
        except Exception:
            LOG.warning("ember_demonstration_upload_discard_failed", exc_info=True)

    async def _notice(self, message: str, *, level: Literal["info", "error"] = "info") -> None:
        await self.stream.send({"type": "demonstration_notice", "message": message, "level": level})

    async def _refresh_owner(self) -> None:
        record_key = demonstration_record_key(self.organization_id, self.demonstration_id)
        async with self.cache.get_lock(demonstration_lock_key(self.organization_id, self.demonstration_id)):
            record = decode_demonstration_record(await self.cache.get(record_key))
            if record is None or record.owner != self.owner or record.status not in {"recording", "stopping"}:
                return
            record.owner_seen_at = datetime.now(UTC)
            await self.cache.set(record_key, encode_demonstration_record(record), ex=DEMONSTRATION_TTL)

    async def _stop(self, reason: DemonstrationStopReason) -> None:
        await self._run_control_with_owner_heartbeat(self._flush_and_stop(reason))

    async def _refresh_browser_index(self) -> None:
        browser_key = demonstration_browser_key(self.organization_id, self.browser_session_id)
        async with self.cache.get_lock(f"{browser_key}:lock"):
            indexed_id = await self.cache.get(browser_key)
            if isinstance(indexed_id, bytes):
                indexed_id = indexed_id.decode()
            if indexed_id == self.demonstration_id:
                await self.cache.set(browser_key, self.demonstration_id, ex=DEMONSTRATION_TTL)

    async def _refresh_computer_index(self, human_user_id: str | None) -> None:
        computer_key = demonstration_computer_key(self.organization_id, self.workflow_permanent_id, human_user_id)
        indexed_id = await self.cache.get(computer_key)
        if isinstance(indexed_id, bytes):
            indexed_id = indexed_id.decode()
        if indexed_id == self.demonstration_id:
            await self.cache.set(computer_key, self.demonstration_id, ex=DEMONSTRATION_TTL)

    async def _flush_and_stop(self, reason: DemonstrationStopReason) -> None:
        tap = self.tap
        if tap is not None:
            with contextlib.suppress(Exception):
                await tap.flush()
                reason = await self._drain_tap() or reason
            with contextlib.suppress(Exception):
                await tap.stop()
                reason = await self._drain_tap() or reason
            with contextlib.suppress(Exception):
                await tap.set_intercept_file_chooser_dialog(False)
        # A request still open at stop was never answered; replay states it rather than dropping the step.
        for request in self.file_requests:
            await self._append_event(_skipped_upload_event(request))
        self.file_requests.clear()
        final_url = str(self.page.url or "") if self.page is not None and not self.page.is_closed() else None
        record_key = demonstration_record_key(self.organization_id, self.demonstration_id)
        event_ttl: timedelta | None = None
        async with self.cache.get_lock(demonstration_lock_key(self.organization_id, self.demonstration_id)):
            record = decode_demonstration_record(await self.cache.get(record_key))
            if record is not None and record.owner == self.owner and record.status in {"recording", "stopping"}:
                reason = reason if reason == "cancelled" else record.stop_reason or reason
                record.status = "cancelled" if reason == "cancelled" else "stopped"
                record.stop_reason = reason
                record.owner = None
                record.owner_seen_at = None
                record.final_url = final_url
                event_ttl = DEMONSTRATION_CANCELLED_TTL if record.status == "cancelled" else DEMONSTRATION_TTL
                await self.cache.set(record_key, encode_demonstration_record(record), ex=event_ttl)
                action_count = record.event_count
            else:
                action_count = record.event_count if record is not None else 0
        if event_ttl is not None:
            await expire_demonstration_payload(
                self.cache, self.organization_id, self.demonstration_id, action_count, event_ttl
            )
        if event_ttl == DEMONSTRATION_TTL:
            await self._refresh_browser_index()
            if self.computer and record is not None:
                await self._refresh_computer_index(record.human_user_id)
        await wait_for_driver_releases(
            [
                start_browser_driver_release(self.organization_id, attached)
                for attached in self.recording_ctx.attached_browser_drivers.values()
            ]
        )
        await self.stream.send(
            {
                "type": "demonstration_stopped",
                "demonstration_id": self.demonstration_id,
                "reason": reason,
                "action_count": action_count,
            }
        )
        LOG.info(
            "ember_demonstration_stopped",
            reason=reason,
            action_count=action_count,
            sensitive_count=self.sensitive_count,
            duration_s=round(time.monotonic() - self.started_at, 3),
        )


def _skipped_upload_event(request: dict[str, Any]) -> dict[str, Any]:
    tap_event: TapEvent = request["event"]
    return {
        "ts": datetime.now(UTC).timestamp() * 1000,
        "kind": "upload",
        "selector": request["selector"],
        "source_url": str(tap_event.page.url or ""),
        "frame": request["frame"],
        "field_label": request["field_label"],
        "label": f'Skip file for "{request["field_label"]}"'[:60],
    }


# Only controls are named: other Accessibility text (a message line, a file name, a window title) is content the person
# or a third party wrote, so it never reaches the model as a step name.
DESKTOP_CONTROL_ROLES = frozenset(
    {
        "AXButton",
        "AXMenuItem",
        "AXMenuBarItem",
        "AXMenuButton",
        "AXPopUpButton",
        "AXCheckBox",
        "AXRadioButton",
        "AXTextField",
        "AXTextArea",
        "AXComboBox",
        "AXSlider",
        "AXIncrementor",
        "AXDisclosureTriangle",
    }
)
# Named only on a web page in the person's own browser; elsewhere a link's text is content.
DESKTOP_PAGE_ROLES = frozenset({"AXLink"})

DESKTOP_TEXT_ROLES = frozenset({"AXTextField", "AXTextArea", "AXComboBox"})
# A terminal takes passwords (sudo, ssh) in a plain text area with no secure flag.
DESKTOP_TERMINAL_BUNDLES = frozenset(
    {
        "com.apple.Terminal",
        "com.googlecode.iterm2",
        "dev.warp.Warp-Stable",
        "com.mitchellh.ghostty",
        "net.kovidgoyal.kitty",
        "io.alacritty",
        "com.github.wez.wezterm",
    }
)

# The browser tap's list of field labels whose values are never read (ADR 0047), applied to the computer's fields.
DEMONSTRATION_SECRET_LABEL_PHRASES = (
    "card number",
    "card no",
    "credit card",
    "credit or debit card",
    "debit card",
    "security code",
    "cardholder",
    "cvv",
    "cvv2",
    "cvc",
    "otp",
    "totp",
    "2fa",
    "two factor",
    "one time code",
    "verification code",
    "authenticator code",
    "pin",
    "recovery code",
    "login code",
    "access code",
    "password",
    "passcode",
    "passphrase",
    "api key",
    "apikey",
    "api token",
    "access token",
    "refresh token",
    "auth token",
    "token",
    "access key",
    "secret key",
    "client secret",
    "webhook secret",
    "private key",
    "bearer token",
    "secret value",
    "secret",
    "routing number",
    "account number",
    "bank account",
    "acct",
    "social security number",
    "social security",
    "ssn",
    "passport",
    "tax id",
    "security answer",
    "seed phrase",
    "recovery phrase",
    "iban",
)


def label_names_secret(*labels: str | None) -> bool:
    joined = " ".join(label for label in labels if isinstance(label, str))
    joined = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1 \2", re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", joined))
    haystack = " " + re.sub(r"[^a-z0-9]+", " ", joined.lower().replace("#", " number ")).strip() + " "
    return any(f" {phrase} " in haystack for phrase in DEMONSTRATION_SECRET_LABEL_PHRASES)


def keeps_desktop_value(step: dict[str, Any]) -> bool:
    # An unnamed one-line field is often labelled by separate text the secret phrases cannot be matched against.
    role = step.get("role")
    return (
        role in DESKTOP_TEXT_ROLES
        and step.get("bundle_id") not in DESKTOP_TERMINAL_BUNDLES
        and (role == "AXTextArea" or bool(step.get("target")))
    )


def desktop_event(step: dict[str, Any]) -> dict[str, Any]:
    action = step.get("action")
    role = step.get("role")
    page = desktop_page(step.get("url"))
    named = role in DESKTOP_CONTROL_ROLES or (role in DESKTOP_PAGE_ROLES and page is not None)
    target = step.get("target") if named else None
    if action == "type" and label_names_secret(step.get("target"), step.get("window")):
        action = "secret"
    event: dict[str, Any] = {"kind": "desktop", "action": action}
    for key, value in (
        ("ts", step.get("ts")),
        ("app", step.get("app")),
        ("bundle_id", step.get("bundle_id")),
        ("role", role),
        ("target", target),
        ("value", step.get("value") if action == "type" and keeps_desktop_value(step) else None),
        ("key", step.get("key")),
        ("url", page),
    ):
        if value is not None:
            event[key] = value
    event["label"] = desktop_step_label(event)
    return event


def desktop_page(url: Any) -> str | None:
    # A query or fragment can carry a token and other schemes can name the person's files, so only the page is kept.
    if not isinstance(url, str):
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        return None
    return f"{parts.scheme}://{parts.netloc.rpartition('@')[2]}{parts.path}"


def desktop_step_label(event: dict[str, Any]) -> str:
    app_name = safe_label(event.get("app")) or "an app"
    target = safe_label(event.get("target"))
    action = event.get("action")
    if action in {"click", "double_click", "right_click"}:
        verb = {"click": "Click", "double_click": "Double-click", "right_click": "Right-click"}[action]
        text = f'{verb} "{target}" in {app_name}' if target else f"{verb} in {app_name}"
    elif action == "type":
        text = f'Type into "{target}" in {app_name}' if target else f"Type in {app_name}"
    elif action == "secret":
        text = f"Fill a secure field in {app_name} (value not recorded)"
    elif action == "key":
        text = f"Press {safe_label(event.get('key')) or 'a key'} in {app_name}"
    elif action == "scroll":
        text = f"Scroll in {app_name}"
    elif action == "drag":
        text = f"Drag in {app_name}"
    elif action == "navigate":
        page = safe_label(re.sub(r"^https?://", "", str(event.get("url") or "")))
        text = f"On {page} in {app_name}" if page else f"On a new page in {app_name}"
    elif action == "gap":
        return "Some steps on this Mac were not recorded"
    else:
        text = f"Act in {app_name}"
    return text if len(text) <= 80 else text[:79] + "…"


def safe_label(value: str | None) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(redact_raw_secrets_for_prompt(value).replace('"', "").split())[:200]


def note_label(text: str) -> str:
    return "Note: " + "\n".join(line for line in (safe_label(line) for line in text.splitlines()) if line)


def _target_label(packet: Any, max_name: int = 200) -> str:
    role_name = packet.get("role_name") if isinstance(packet, dict) else None
    if not isinstance(role_name, dict):
        role_name = {}
    name = safe_label(role_name.get("accessible_name"))[:max_name].rstrip()
    if name:
        return f'"{name}"'
    role = safe_label(role_name.get("role")) or "item"
    if isinstance(packet, dict) and packet.get("name_withheld") is True:
        return f"{role} (name withheld)"
    return f"an unlabeled {role}"


def _event_label(event: dict[str, Any]) -> str:
    kind = event.get("kind")
    if kind == "click":
        return f"Click {_target_label(event.get('packet'))}"[:60]
    if kind == "drag":
        source = _target_label(event.get("packet"), max_name=20)
        target = _target_label(event.get("target_packet"), max_name=20)
        return f"Drag {source} to {target}"[:60]
    if kind == "hover":
        return f"Hover {_target_label(event.get('packet'))}"[:60]
    if kind == "type":
        value = event.get("value")
        text = redact_raw_secrets_for_prompt(value) if isinstance(value, str) else ""
        return f'Type "{text}"'[:60]
    if kind == "select":
        label = event.get("label") or event.get("value") or "option"
        return f'Select "{safe_label(str(label))}"'[:60]
    if kind == "key":
        return f"Press {event.get('key') or 'key'}"[:60]
    if kind == "navigate":
        return f"Go to {_url_label(event.get('url'))}"[:60]
    if kind == "tab_switch":
        verb = "Open new tab" if event.get("new_tab") else "Switch to tab"
        return f"{verb} {_url_label(event.get('url'))}"[:60]
    return "Action"


def _tab_event_url(event: TapEvent) -> str:
    # The live page URL may already reflect what this event did, so prefer the URL the tap captured.
    if event.is_main_frame:
        key = "source_url" if event.payload.get("kind") == "navigate" else "url"
        captured = event.payload.get(key)
        if isinstance(captured, str) and captured:
            return captured
    return str(event.page.url or "")


def _url_label(url: Any) -> str:
    parsed = None
    try:
        parsed = urlsplit(url) if isinstance(url, str) else None
        host = parsed.hostname if parsed is not None else None
        port = f":{parsed.port}" if parsed is not None and parsed.port is not None else ""
    except ValueError:
        host = None
        port = ""
    destination = f"{host}{port}{parsed.path}" if parsed is not None and host is not None else "page"
    return redact_raw_secrets_for_prompt(destination)

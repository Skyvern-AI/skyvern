import asyncio
import hashlib
import json
import os
import re
import shutil
import zipfile
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Iterable, Iterator, Sequence
from contextlib import ExitStack, aclosing, asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import BinaryIO

import structlog
from fastapi import HTTPException, status
from fastapi.responses import FileResponse
from pydantic import JsonValue
from starlette.types import Receive, Scope, Send

from skyvern.config import settings
from skyvern.forge import app
from skyvern.forge.log_redaction import strip_artifact_url_query
from skyvern.forge.sdk.api.files import (
    LARGE_OUTPUTS_TEMP_DIR_PREFIX,
    make_run_temp_directory,
    parse_uri_to_path,
    sanitize_filename,
)
from skyvern.forge.sdk.artifact.models import Artifact, ArtifactType
from skyvern.forge.sdk.artifact.signing import parse_artifact_content_url
from skyvern.forge.sdk.artifact.storage.base import (
    StreamingArtifactStorage,
    artifact_filename_from_uri,
    dedupe_run_scoped_download_artifacts,
)
from skyvern.forge.sdk.artifact.storage.browser_profile_archive import run_profile_io
from skyvern.forge.sdk.schemas.workflow_runs import WorkflowRunBlock, WorkflowRunTimeline
from skyvern.forge.sdk.services.artifact_read_access import readable_artifact_ids
from skyvern.forge.sdk.services.browser_session_artifacts import (
    REDACTED_ARTIFACT,
    REDACTED_URL,
    browser_session_artifact_read,
)
from skyvern.forge.sdk.services.request_principal import RequestPrincipal
from skyvern.forge.sdk.services.request_reads import (
    RunStatusLinkCapture,
    RunStatusLinks,
    artifact_link_digest,
    defer_file_link_issuance,
    note_artifact_reads,
)
from skyvern.forge.sdk.workflow.large_outputs import LargeOutputs
from skyvern.forge.sdk.workflow.models.workflow import WorkflowRunWithWorkflowResponse
from skyvern.forge.sdk.workflow.schedules import as_utc
from skyvern.forge.sdk.workflow.service import _run_status_artifact_urls, _workflow_output_artifact_urls

LOG = structlog.get_logger()

EVIDENCE_OMITTED_COUNT_HEADER = "X-Evidence-Omitted-Count"

_MB = 1024 * 1024
MAX_ARTIFACT_BYTES = 200 * _MB
MAX_FILE_BYTES = 100 * _MB
MAX_ARTIFACTS = 1_000
MAX_RECORD_BYTES = 50 * _MB
# The production load balancer drops a request that stays idle for 120 seconds.
BUILD_SECONDS = 60
SEND_SECONDS = 300
_CHUNK_BYTES = _MB
_MAX_NAME_LENGTH = 60
# Held until the archive is sent, so it also bounds how many finished archives wait on disk.
_slots = asyncio.Semaphore(2)

_SCREENSHOT_TYPES = [
    ArtifactType.SCREENSHOT,
    ArtifactType.SCREENSHOT_LLM,
    ArtifactType.SCREENSHOT_ACTION,
    ArtifactType.SCREENSHOT_FINAL,
    ArtifactType.SCREENSHOT_PRE_SUBMIT,
]
_TYPE_ORDER = {
    ArtifactType.DOWNLOAD: 0,
    **dict.fromkeys(_SCREENSHOT_TYPES, 1),
    ArtifactType.RECORDING: 2,
}
_RUN_FIELDS_LEFT_OUT = {"workflow", "extra_http_headers", "cdp_connect_headers"}
_NOTES = [
    (
        "Only screenshots, recordings and downloaded files are included. Internal files, such as model prompts and "
        "responses, network captures, browser traces, logs and page source, are not included."
    ),
    "Items the requester cannot open are not listed.",
    "Files that belong to other runs are not included, even when an output refers to them.",
    (
        "This archive is a snapshot taken at generated_at. A recording can still change after that if the run's "
        "browser is still open."
    ),
    "A file stored without a database row is listed only if run details returned it.",
    (
        "Links to the files this run lists are stored without their signatures. Any other link, such as one given to "
        "the run as an input, is kept as recorded and can still open its file."
    ),
]


class OmissionReason(StrEnum):
    expired = "expired"
    unavailable = "unavailable"
    session_recording = "session_recording"
    file_too_large = "file_too_large"
    total_size_limit = "total_size_limit"
    entry_limit = "entry_limit"
    time_limit = "time_limit"


@dataclass(frozen=True)
class _Omission:
    reason: OmissionReason
    kind: ArtifactType
    artifact_id: str | None = None
    name: str | None = None


@dataclass
class _Evidence:
    files: list[Artifact] = field(default_factory=list)
    refused_ids: set[str] = field(default_factory=set)
    omissions: list[_Omission] = field(default_factory=list)


@dataclass(frozen=True)
class _Records:
    run: JsonValue
    timeline: JsonValue
    urls: set[str]
    artifact_ids: set[str]
    listed_files: list[dict[str, JsonValue]]


@dataclass
class _RunScope:
    """The IDs that tie an artifact row to the exported run or a run nested in its timeline."""

    run_ids: set[str]
    task_ids: set[str] = field(default_factory=set)
    artifact_ids: set[str] = field(default_factory=set)
    task_v2_ids: set[str] = field(default_factory=set)

    def owns(self, artifact: Artifact) -> bool:
        if not self.run_ids.isdisjoint((artifact.workflow_run_id, artifact.run_id, artifact.observer_cruise_id)):
            return True
        # A recording tied to the run by anything weaker can cover a whole browser session.
        if artifact.artifact_type == ArtifactType.RECORDING:
            return False
        return artifact.task_id in self.task_ids or artifact.artifact_id in self.artifact_ids


class _LeftOut(Exception):
    def __init__(self, reason: OmissionReason) -> None:
        self.reason = reason


class _StagedArchive(FileResponse):
    def __init__(self, on_sent: ExitStack, path: Path, filename: str, omitted: int) -> None:
        self._on_sent = on_sent
        super().__init__(
            path,
            media_type="application/zip",
            filename=filename,
            headers={
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
                EVIDENCE_OMITTED_COUNT_HEADER: str(omitted),
            },
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        with self._on_sent:
            async with asyncio.timeout(SEND_SECONDS):
                await super().__call__(scope, receive, send)


@asynccontextmanager
async def evidence_deadline(started: float) -> AsyncIterator[None]:
    try:
        async with asyncio.timeout_at(started + BUILD_SECONDS) as timeout:
            yield
    except TimeoutError:
        if not timeout.expired():
            raise
        raise HTTPException(
            status.HTTP_503_SERVICE_UNAVAILABLE, "The evidence download took too long to prepare. Try again."
        ) from None


async def build_run_evidence(
    run: WorkflowRunWithWorkflowResponse,
    captured: RunStatusLinkCapture,
    read_timeline: Callable[[], Awaitable[Sequence[WorkflowRunTimeline]]],
    *,
    organization_id: str,
    principal: RequestPrincipal,
    started: float,
    is_disconnected: Callable[[], Awaitable[bool]],
) -> FileResponse:
    """Stage the archive on disk before responding, so a failed build is an HTTP error and never a cut-off ZIP."""
    with ExitStack() as held:
        async with evidence_deadline(started):
            await _slots.acquire()
            held.callback(_slots.release)
            # The hourly temp sweep covers this prefix, so a killed process leaves nothing behind for good.
            scratch = make_run_temp_directory(prefix=LARGE_OUTPUTS_TEMP_DIR_PREFIX)
            held.callback(shutil.rmtree, scratch, ignore_errors=True)
            large_outputs = await _read_large_outputs(run, captured.large_outputs)
            with browser_session_artifact_read(principal), defer_file_link_issuance():
                rows = _in_execution_order(await read_timeline())
            records = await run_profile_io(_read_records, run, large_outputs, rows)
            evidence = await _find_evidence(run, captured.links, rows, records, organization_id, principal)
            run_bytes, timeline_bytes = await run_profile_io(_encode_records, records, evidence.refused_ids)
        path = Path(scratch) / "evidence.zip"
        omitted = await _write_archive(
            path,
            run,
            rows,
            run_bytes,
            timeline_bytes,
            evidence,
            started=started,
            is_disconnected=is_disconnected,
        )
        return _StagedArchive(held.pop_all(), path, f"{run.workflow_run_id}-evidence.zip", omitted)


async def _read_large_outputs(run: WorkflowRunWithWorkflowResponse, large: LargeOutputs | None) -> bytes | None:
    """The outputs the run read set aside, refused by size before they or the timeline are loaded."""
    if large is None or run.outputs != large.stand_in:
        return None
    outputs = await large.read(MAX_RECORD_BYTES)
    if outputs is None:
        raise _records_too_large()
    return outputs


def _records_too_large() -> HTTPException:
    return HTTPException(
        status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
        f"This run's records are larger than the {MAX_RECORD_BYTES // _MB} MB evidence limit.",
    )


def _in_execution_order(items: Sequence[WorkflowRunTimeline]) -> list[WorkflowRunTimeline]:
    # The timeline read is newest first, and splices nested Task V2 rows in unsorted, so reversing alone is not enough.
    ordered = sorted(items[::-1], key=lambda item: as_utc(item.created_at))
    return [
        item.model_copy(
            update={
                "block": item.block and _block_in_execution_order(item.block),
                "task_v2_blocks": item.task_v2_blocks
                and [_block_in_execution_order(block) for block in item.task_v2_blocks],
                "children": _in_execution_order(item.children),
            }
        )
        for item in ordered
    ]


def _block_in_execution_order(block: WorkflowRunBlock) -> WorkflowRunBlock:
    actions = sorted(block.actions[::-1], key=lambda action: as_utc(action.created_at or block.created_at))
    return block.model_copy(
        update={
            "actions": [
                action.model_copy(update={"download_url": action.download_url and _without_query(action.download_url)})
                for action in actions
            ]
        }
    )


def _without_query(url: str) -> str:
    return url.partition("?")[0]


def _timeline_rows(items: Iterable[WorkflowRunTimeline]) -> Iterator[WorkflowRunTimeline]:
    for item in items:
        yield item
        yield from _timeline_rows(item.children)


def _read_records(
    run: WorkflowRunWithWorkflowResponse, large_outputs: bytes | None, rows: list[WorkflowRunTimeline]
) -> _Records:
    run_json = run.model_dump(mode="json", by_alias=True, exclude=_RUN_FIELDS_LEFT_OUT)
    if large_outputs is not None:
        run_json["outputs"] = json.loads(large_outputs)
    timeline_json = [row.model_dump(mode="json", by_alias=True) for row in rows]
    return _Records(
        run=run_json,
        timeline=timeline_json,
        urls={*_run_status_artifact_urls(run), *_workflow_output_artifact_urls([run_json, timeline_json])},
        artifact_ids=_referenced_artifact_ids([run_json, timeline_json]),
        listed_files=list(_listed_files([run_json, timeline_json])),
    )


def _json_objects(value: JsonValue) -> Iterator[dict[str, JsonValue]]:
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _json_objects(child)
    elif isinstance(value, list):
        for child in value:
            yield from _json_objects(child)


def _text(item: dict[str, JsonValue], key: str) -> str | None:
    value = item.get(key)
    return value if isinstance(value, str) and value else None


def _referenced_artifact_ids(records: JsonValue) -> set[str]:
    referenced: set[str] = set()
    for item in _json_objects(records):
        for key, value in item.items():
            if key.endswith("artifact_id") and isinstance(value, str):
                referenced.add(value)
            elif key.endswith("artifact_ids") and isinstance(value, list):
                referenced.update(entry for entry in value if isinstance(entry, str))
    return referenced


def _listed_files(records: JsonValue) -> Iterator[dict[str, JsonValue]]:
    for item in _json_objects(records):
        files = item.get("downloaded_files")
        if isinstance(files, list):
            yield from (file for file in files if isinstance(file, dict) and file.get("url") != REDACTED_URL)


def _run_scope(run: WorkflowRunWithWorkflowResponse, rows: list[WorkflowRunTimeline]) -> _RunScope:
    scope = _RunScope(run_ids={run.workflow_run_id})
    if run.task_v2:
        scope.task_v2_ids.add(run.task_v2.observer_cruise_id)
    scope.artifact_ids.update(file.artifact_id for file in run.downloaded_files or () if file.artifact_id)
    for row in _timeline_rows(rows):
        if row.thought:
            scope.task_v2_ids.add(row.thought.observer_cruise_id)
        nested_run_ids = [block.block_workflow_run_id for block in row.task_v2_blocks or ()]
        scope.run_ids.update(run_id for run_id in nested_run_ids if run_id)
        for block in (*([row.block] if row.block else []), *(row.task_v2_blocks or ())):
            scope.run_ids.add(block.workflow_run_id)
            scope.task_ids.update(item.task_id for item in (block, *block.actions) if item.task_id)
            scope.artifact_ids.update(
                action.screenshot_artifact_id for action in block.actions if action.screenshot_artifact_id
            )
    scope.run_ids |= scope.task_v2_ids
    return scope


def _artifact_id_from_link(url: str, links: RunStatusLinks | None) -> str | None:
    link = links.artifacts_by_url_digest.get(artifact_link_digest(url)) if links else None
    if link and link.artifact_id:
        return link.artifact_id
    parsed = parse_artifact_content_url(url, settings.SKYVERN_BASE_URL)
    return parsed.artifact_id if parsed and parsed.artifact_id.startswith("a_") else None


async def _find_evidence(
    run: WorkflowRunWithWorkflowResponse,
    links: RunStatusLinks | None,
    timeline: list[WorkflowRunTimeline],
    records: _Records,
    organization_id: str,
    principal: RequestPrincipal,
) -> _Evidence:
    scope = _run_scope(run, timeline)
    linked_ids = {url: _artifact_id_from_link(url, links) for url in records.urls}
    referenced = records.artifact_ids | scope.artifact_ids
    referenced.update(artifact_id for artifact_id in linked_ids.values() if artifact_id)

    rows = await _read_artifact_rows(scope, sorted(referenced), organization_id)
    own_recordings = any(row.artifact_type == ArtifactType.RECORDING and scope.owns(row) for row in rows.values())
    session_recording_ids: set[str] = set()
    if not own_recordings and run.browser_session_id:
        for row in await app.DATABASE.artifacts.list_artifacts_for_browser_session_by_type(
            run.browser_session_id, organization_id, ArtifactType.RECORDING
        ):
            rows[row.artifact_id] = row
            session_recording_ids.add(row.artifact_id)

    readable = await readable_artifact_ids(rows.values(), principal)
    selected = [
        row
        for row in rows.values()
        if row.artifact_id in readable and row.artifact_type in _TYPE_ORDER and scope.owns(row)
    ]
    # Pair up only readable copies, so a refused copy never hides one the requester can open.
    downloads = dedupe_run_scoped_download_artifacts(
        [row for row in selected if row.artifact_type == ArtifactType.DOWNLOAD]
    )
    files = sorted(
        [*downloads, *(row for row in selected if row.artifact_type != ArtifactType.DOWNLOAD)],
        key=lambda row: (_TYPE_ORDER[row.artifact_type], as_utc(row.created_at), row.artifact_id),
    )
    evidence = _Evidence(
        files=files[:MAX_ARTIFACTS],
        refused_ids=rows.keys() - readable,
        omissions=[_omit(row, OmissionReason.entry_limit) for row in files[MAX_ARTIFACTS:]],
    )
    await app.ARTIFACT_MANAGER.mark_archived_artifacts(evidence.files)

    covers_session = bool(session_recording_ids & readable)
    for url in run.recording_urls or ():
        artifact_id = linked_ids.get(url)
        recording = rows.get(artifact_id) if artifact_id else None
        if artifact_id and recording is None:
            evidence.omissions.append(_Omission(OmissionReason.unavailable, ArtifactType.RECORDING, artifact_id))
        elif recording is None or (recording.artifact_id in readable and not scope.owns(recording)):
            covers_session = True
    if covers_session:
        evidence.omissions.append(_Omission(OmissionReason.session_recording, ArtifactType.RECORDING))
    if run.recording_archived and not own_recordings:
        evidence.omissions.append(_Omission(OmissionReason.expired, ArtifactType.RECORDING))
    evidence.omissions.extend(
        _Omission(OmissionReason.unavailable, ArtifactType.SCREENSHOT)
        for url in run.screenshot_urls or ()
        if linked_ids.get(url) not in rows
    )
    evidence.omissions.extend(_files_without_rows(records.listed_files, linked_ids, rows))
    return evidence


async def _read_artifact_rows(scope: _RunScope, referenced_ids: list[str], organization_id: str) -> dict[str, Artifact]:
    artifacts = app.DATABASE.artifacts
    rows: list[Artifact] = []
    for run_id in sorted(scope.run_ids - scope.task_v2_ids):
        found = await artifacts.get_artifacts_for_run(run_id, organization_id, list(_TYPE_ORDER))
        rows.extend(found if isinstance(found, list) else ())
    for run_id in sorted(scope.run_ids):
        for artifact_type in (ArtifactType.DOWNLOAD, ArtifactType.RECORDING):
            rows.extend(await artifacts.list_artifacts_for_run_by_type(run_id, organization_id, artifact_type))
    for task_v2_id in sorted(scope.task_v2_ids):
        rows.extend(
            await artifacts.get_artifacts_by_entity_id(
                organization_id=organization_id,
                task_v2_id=task_v2_id,
                artifact_types=_SCREENSHOT_TYPES,
                include_legacy_null_org=False,
            )
        )
    # Step screenshots saved in bulk carry a task ID but no run ID.
    for task_id in sorted(scope.task_ids):
        rows.extend(
            await artifacts.get_artifacts_by_entity_id(
                organization_id=organization_id,
                task_id=task_id,
                artifact_types=_SCREENSHOT_TYPES,
                include_legacy_null_org=False,
            )
        )
    rows.extend(await artifacts.get_artifacts_by_ids(referenced_ids, organization_id))
    return {row.artifact_id: row for row in rows}


def _files_without_rows(
    listed_files: list[dict[str, JsonValue]], linked_ids: dict[str, str | None], rows: dict[str, Artifact]
) -> list[_Omission]:
    downloads = [row for row in rows.values() if row.artifact_type == ArtifactType.DOWNLOAD]
    checksums = {row.checksum for row in downloads if row.checksum}
    names = {_artifact_name(row) for row in downloads}
    names_without_checksum = {_artifact_name(row) for row in downloads if not row.checksum}
    missing: dict[str, _Omission] = {}
    for file in listed_files:
        url, name, checksum = _text(file, "url") or "", _text(file, "filename"), _text(file, "checksum")
        key = checksum or _without_query(url) or name
        if not key or (_text(file, "artifact_id") or linked_ids.get(url)) in rows:
            continue
        # Two files can share a name, so the name counts only when a checksum cannot tell them apart.
        if checksum in checksums or name in (names_without_checksum if checksum else names):
            continue
        missing[key] = _Omission(OmissionReason.unavailable, ArtifactType.DOWNLOAD, name=name)
    return list(missing.values())


def _artifact_name(artifact: Artifact) -> str:
    return artifact.download_filename or os.path.basename(
        artifact.bundle_key or artifact_filename_from_uri(artifact.uri)
    )


def _omit(artifact: Artifact, reason: OmissionReason) -> _Omission:
    return _Omission(reason, artifact.artifact_type, artifact.artifact_id, _artifact_name(artifact))


def _encode_records(records: _Records, refused_ids: set[str]) -> tuple[bytes, bytes]:
    refused = "|".join(re.escape(artifact_id) for artifact_id in sorted(refused_ids))
    refused_text = re.compile(rf"(?:{refused})(?!\d)") if refused else None
    presigned = [url for url in records.urls if "?" in strip_artifact_url_query(url)]

    def clean_text(text: str) -> str:
        if "?" in text:
            text = strip_artifact_url_query(text)
            for url in presigned:
                if url in text:
                    text = text.replace(url, _without_query(url))
        return refused_text.sub(REDACTED_ARTIFACT, text) if refused_text else text

    def clean(value: JsonValue) -> JsonValue:
        if isinstance(value, str):
            return clean_text(value)
        if isinstance(value, list):
            return [
                clean(entry)
                for entry in value
                if not (isinstance(entry, dict) and _text(entry, "artifact_id") in refused_ids)
            ]
        if isinstance(value, dict):
            return {clean_text(key): clean(entry) for key, entry in value.items()}
        return value

    encoded = _to_json(clean(records.run)), _to_json(clean(records.timeline))
    if sum(map(len, encoded)) > MAX_RECORD_BYTES:
        raise _records_too_large()
    return encoded


def _to_json(value: JsonValue) -> bytes:
    # A lone surrogate has no UTF-8 form; backslashreplace writes it as the JSON escape for the same character.
    return json.dumps(value, ensure_ascii=False, indent=2).encode(errors="backslashreplace")


def _over_limit(size: int, room: int) -> OmissionReason | None:
    if size > MAX_FILE_BYTES:
        return OmissionReason.file_too_large
    return OmissionReason.total_size_limit if size > room else None


async def _read_content(artifact: Artifact, room: int) -> AsyncGenerator[bytes]:
    """The bytes the artifact content route returns, refused before the read when the size is already known."""
    storage = app.STORAGE
    try:
        if isinstance(storage, StreamingArtifactStorage) and storage.can_stream_artifact(artifact):
            stream = await storage.open_artifact_stream(artifact)
            if stream is None:
                raise _LeftOut(OmissionReason.unavailable)
            try:
                if reason := _over_limit(stream.content_length, room):
                    raise _LeftOut(reason)
                received = 0
                async for chunk in stream.iter_chunks(_CHUNK_BYTES):
                    received += len(chunk)
                    yield chunk
                if received != stream.content_length:
                    raise _LeftOut(OmissionReason.unavailable)
            finally:
                await stream.aclose()
            return
        known_size = artifact.file_size
        if artifact.uri.startswith("file://"):
            known_size = os.path.getsize(parse_uri_to_path(artifact.uri))
        if known_size and (reason := _over_limit(known_size, room)):
            raise _LeftOut(reason)
        content = await app.ARTIFACT_MANAGER.retrieve_artifact(artifact)
    except _LeftOut:
        raise
    except Exception as exc:
        LOG.warning("Run evidence file could not be read", artifact_id=artifact.artifact_id, exc_info=True)
        raise _LeftOut(OmissionReason.unavailable) from exc
    if content is None:
        raise _LeftOut(OmissionReason.unavailable)
    yield content


def _append(target: BinaryIO, digest: "hashlib._Hash", chunk: bytes) -> None:
    target.write(chunk)
    digest.update(chunk)


async def _stage_file(artifact: Artifact, target_path: Path, room: int) -> tuple[int, str]:
    size, digest = 0, hashlib.sha256()
    with target_path.open("wb") as target:
        async with aclosing(_read_content(artifact, room)) as chunks:
            async for chunk in chunks:
                size += len(chunk)
                if reason := _over_limit(size, room):
                    raise _LeftOut(reason)
                await run_profile_io(_append, target, digest, chunk)
    return size, digest.hexdigest()


def _archive_path(index: int, artifact: Artifact) -> str:
    stem, extension = os.path.splitext(sanitize_filename(_artifact_name(artifact)))
    extension = extension[:12]
    name = f"{stem[: _MAX_NAME_LENGTH - len(extension)]}{extension}".rstrip(" .")
    return f"artifacts/{artifact.artifact_type}/{index:04d}_{name}"


async def _write_archive(
    path: Path,
    run: WorkflowRunWithWorkflowResponse,
    timeline: list[WorkflowRunTimeline],
    run_bytes: bytes,
    timeline_bytes: bytes,
    evidence: _Evidence,
    *,
    started: float,
    is_disconnected: Callable[[], Awaitable[bool]],
) -> int:
    staged = path.with_name("file")
    room = MAX_ARTIFACT_BYTES
    included: list[dict[str, JsonValue]] = []
    read: list[Artifact] = []
    omissions = list(evidence.omissions)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        await run_profile_io(archive.writestr, "run.json", run_bytes)
        await run_profile_io(archive.writestr, "timeline.json", timeline_bytes)
        for index, artifact in enumerate(evidence.files, 1):
            if await is_disconnected():
                raise HTTPException(499, "Download client disconnected.")
            if artifact.archived:
                omissions.append(_omit(artifact, OmissionReason.expired))
                continue
            try:
                async with asyncio.timeout_at(started + BUILD_SECONDS) as timeout:
                    size, sha256 = await _stage_file(artifact, staged, room)
            except _LeftOut as left_out:
                omissions.append(_omit(artifact, left_out.reason))
                continue
            except TimeoutError:
                if not timeout.expired():
                    raise
                omissions.append(_omit(artifact, OmissionReason.time_limit))
                continue
            archive_path = _archive_path(index, artifact)
            await run_profile_io(archive.write, staged, archive_path, zipfile.ZIP_STORED)
            room -= size
            read.append(artifact)
            included.append(
                {
                    "artifact_id": artifact.artifact_id,
                    "kind": artifact.artifact_type,
                    "name": _artifact_name(artifact),
                    "path": archive_path,
                    "size": size,
                    "sha256": sha256,
                }
            )
        manifest = _manifest(run, timeline, included, omissions)
        await run_profile_io(archive.writestr, "manifest.json", _to_json(manifest))
    staged.unlink(missing_ok=True)
    note_artifact_reads(read)
    return len(omissions)


def _manifest(
    run: WorkflowRunWithWorkflowResponse,
    timeline: list[WorkflowRunTimeline],
    included: list[dict[str, JsonValue]],
    omissions: list[_Omission],
) -> dict[str, JsonValue]:
    reasons = {
        OmissionReason.expired: "Moved to long-term storage, so it can no longer be opened.",
        OmissionReason.unavailable: (
            "This archive could not read it. It may be missing from storage, or it may still open from run details."
        ),
        OmissionReason.session_recording: (
            "The recording covers the whole browser session and may include other activity."
        ),
        OmissionReason.file_too_large: f"Larger than the {MAX_FILE_BYTES // _MB} MB limit for one file.",
        OmissionReason.total_size_limit: f"Did not fit in the {MAX_ARTIFACT_BYTES // _MB} MB limit for all files.",
        OmissionReason.entry_limit: f"Past the limit of {MAX_ARTIFACTS} files.",
        OmissionReason.time_limit: "There was no time left to read it.",
    }

    def timestamp(value: datetime | None) -> str | None:
        return as_utc(value).isoformat() if value else None

    return {
        "manifest_version": 1,
        "workflow_run_id": run.workflow_run_id,
        "status": run.status,
        "created_at": timestamp(run.created_at),
        "started_at": timestamp(run.started_at),
        "finished_at": timestamp(run.finished_at),
        "generated_at": timestamp(datetime.now(UTC)),
        "records": [
            {"path": "run.json", "fields_left_out": sorted(_RUN_FIELDS_LEFT_OUT)},
            {
                "path": "timeline.json",
                "count": sum(1 for _ in _timeline_rows(timeline)),
                "order": "Oldest first at every level.",
            },
        ],
        "limits": {
            "all_files_bytes": MAX_ARTIFACT_BYTES,
            "one_file_bytes": MAX_FILE_BYTES,
            "files": MAX_ARTIFACTS,
            "records_bytes": MAX_RECORD_BYTES,
            "build_seconds": BUILD_SECONDS,
            "send_seconds": SEND_SECONDS,
        },
        "included": list(included),
        "omitted": [
            {
                "artifact_id": omission.artifact_id,
                "kind": omission.kind,
                "name": omission.name,
                "reason": omission.reason,
                "detail": reasons[omission.reason],
            }
            for omission in omissions
        ],
        "notes": list(_NOTES),
    }

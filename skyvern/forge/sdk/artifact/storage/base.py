import asyncio
import os
from abc import ABC, abstractmethod
from collections import Counter
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO, Protocol, cast
from urllib.parse import unquote, urlsplit

import structlog

from skyvern.constants import BROWSER_CELL_DOWNLOAD_CDP_PATH, BROWSER_DOWNLOADING_SUFFIX
from skyvern.forge import app
from skyvern.forge.sdk.artifact.models import Artifact, ArtifactType, LogEntityType
from skyvern.forge.sdk.artifact.signing import SENSITIVE_ARTIFACT_TYPES, SENSITIVE_ARTIFACT_URL_EXPIRY_SECONDS
from skyvern.forge.sdk.artifact.utils import (
    is_browser_cell_download_artifact,
    is_browser_cell_download_uri,
    local_disk_errors,
)
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.models import Step
from skyvern.forge.sdk.schemas.ai_suggestions import AISuggestion
from skyvern.forge.sdk.schemas.files import FileInfo
from skyvern.forge.sdk.schemas.task_v2 import TaskV2, Thought
from skyvern.forge.sdk.schemas.workflow_runs import WorkflowRunBlock
from skyvern.forge.sdk.workflow.loop_download_filter import DownloadedFileSignature

if TYPE_CHECKING:
    from skyvern.forge.sdk.schemas.persistent_browser_sessions import PersistentBrowserSession

LOG = structlog.get_logger()

# Hour-granularity equivalent of the sensitive cap for the GCS/Azure signing
# clients, whose APIs take hours; max() keeps a future sub-hour cap from
# truncating to zero.
SENSITIVE_SHARE_URL_EXPIRY_HOURS = max(1, SENSITIVE_ARTIFACT_URL_EXPIRY_SECONDS // 3600)


async def resolve_current_attempt(
    workflow_run_id: str | None,
    attempt_number: int | None = None,
) -> tuple[int, datetime | None]:
    """Resolve the current attempt from durable rows and the process-local context.

    A workflow context can be absent while cleanup is running, including when context
    initialization failed. The attempt rows are therefore the durable fallback. Read them once
    so callers can use the same attempt number and start time for the entire save operation. An
    explicit attempt number takes precedence over the live context and the latest durable row.
    """
    if workflow_run_id is None:
        return attempt_number if attempt_number is not None else 1, None

    attempts = await app.DATABASE.workflow_run_attempts.get_attempts(workflow_run_id)
    if not attempts:
        return attempt_number if attempt_number is not None else 1, None

    resolved_attempt_number = attempt_number
    if resolved_attempt_number is None:
        context = app.WORKFLOW_CONTEXT_MANAGER.workflow_run_contexts.get(workflow_run_id)
        resolved_attempt_number = (
            context.attempt_number if context is not None else max(row.attempt_number for row in attempts)
        )
    attempt = next((row for row in attempts if row.attempt_number == resolved_attempt_number), None)
    return resolved_attempt_number, attempt.started_at if attempt is not None else None


async def resolve_download_attempt(
    organization_id: str,
    run_id: str | None,
    attempt_number: int | None = None,
) -> tuple[str | None, int, datetime | None]:
    """Use the workflow owning the shared download directory, not the saving child."""
    workflow_run_id = run_id
    if run_id is not None and run_id.startswith("tsk_v2_"):
        run = await app.DATABASE.tasks.get_run(run_id, organization_id=organization_id)
        if run is not None and run.parent_workflow_run_id:
            workflow_run_id = run.parent_workflow_run_id
        else:
            task = await app.DATABASE.observer.get_task_v2(run_id, organization_id=organization_id)
            workflow_run_id = task.workflow_run_id if task is not None else None
    if workflow_run_id is None or not workflow_run_id.startswith("wr_"):
        return None, 1, None

    # Every reader treats attempt 1 as unscoped, so a run live in this process on its first attempt
    # is resolved without the ancestry walk or the attempt rows. A child run resolves durably: its
    # downloads belong to the root's attempt.
    context = skyvern_context.current()
    if (
        attempt_number is None
        and context is not None
        and context.root_workflow_run_id == workflow_run_id
        and app.WORKFLOW_CONTEXT_MANAGER.get_attempt_number(workflow_run_id) <= 1
        and app.WORKFLOW_CONTEXT_MANAGER.has_workflow_run_context(workflow_run_id)
    ):
        return workflow_run_id, 1, None

    initial_workflow_run_id = workflow_run_id
    visited: set[str] = set()
    while workflow_run_id not in visited:
        visited.add(workflow_run_id)
        workflow_run = await app.DATABASE.workflow_runs.get_workflow_run(
            workflow_run_id, organization_id=organization_id
        )
        if workflow_run is None or not workflow_run.parent_workflow_run_id:
            break
        workflow_run_id = workflow_run.parent_workflow_run_id
    else:
        raise ValueError("Cycle in download owner workflow ancestry")

    context = skyvern_context.current()
    saving_workflow_run_id = context.workflow_run_id if context and context.workflow_run_id else initial_workflow_run_id
    if saving_workflow_run_id != workflow_run_id:
        attempt_number = None
    number, started_at = await resolve_current_attempt(workflow_run_id, attempt_number=attempt_number)
    return workflow_run_id, number, started_at


async def resolve_download_attempt_fail_open(
    organization_id: str,
    run_id: str | None,
    attempt_number: int | None = None,
) -> tuple[str | None, int, datetime | None]:
    """Resolve the owner and attempt; a failed lookup treats every file as current instead of none."""
    try:
        return await resolve_download_attempt(organization_id, run_id, attempt_number=attempt_number)
    except Exception:
        LOG.warning(
            "Failed to resolve download attempt; treating every downloaded file as current",
            organization_id=organization_id,
            run_id=run_id,
            attempt_number=attempt_number,
            exc_info=True,
        )
        return None, attempt_number or 1, None


async def get_download_retry_started_at(organization_id: str | None, run_id: str | None) -> datetime | None:
    _, attempt_number, started_at = await resolve_download_attempt_fail_open(organization_id or "", run_id)
    if attempt_number <= 1 or started_at is None:
        return None
    return started_at.replace(tzinfo=UTC) if started_at.tzinfo is None else started_at


def is_file_from_retry_attempt(file_path: str, attempt_started_at: datetime | None) -> bool:
    """Whether a local file was modified at or after the current attempt started.

    An unknown start time keeps the file: re-saving a stale file under the current attempt is
    recoverable, while skipping every file loses the download.
    """
    if attempt_started_at is None:
        return True
    if attempt_started_at.tzinfo is None:
        attempt_started_at = attempt_started_at.replace(tzinfo=UTC)
    else:
        attempt_started_at = attempt_started_at.astimezone(UTC)
    try:
        file_modified_at = datetime.fromtimestamp(os.path.getmtime(file_path), tz=UTC)
    except OSError:
        return False
    return file_modified_at >= attempt_started_at


def key_is_org_scoped(key: str, allowed_prefixes: tuple[str, ...]) -> bool:
    """Whether an object key sits under one of the caller's org-scoped prefixes.

    A ``..`` segment is rejected rather than resolved: a bare prefix match on an
    unnormalized key accepts ``{env}/{org_a}/../{org_b}/secret.pdf`` for org_a, and no key
    this service writes ever contains one.
    """
    if any(segment == ".." for segment in key.split("/")):
        return False
    return any(key.startswith(prefix) for prefix in allowed_prefixes)


async def presign_with_sensitive_cap(
    artifacts: list[Artifact],
    presign: Callable[[list[str]], Awaitable[list[str] | None]],
    presign_sensitive: Callable[[list[str]], Awaitable[list[str] | None]],
    presign_download: Callable[[list[str]], Awaitable[list[str] | None]] | None = None,
) -> list[str] | None:
    """Batch-presign artifact URIs, routing screenshots/recordings through the
    TTL-capped variant (SKY-12527) and downloaded files through ``presign_download``
    when given. Order-preserving; None when any underlying call fails, matching the
    clients' all-or-nothing batch contract.
    """

    def mint_for(artifact: Artifact) -> Callable[[list[str]], Awaitable[list[str] | None]]:
        if artifact.artifact_type in SENSITIVE_ARTIFACT_TYPES:
            return presign_sensitive
        if presign_download is not None and artifact.artifact_type == ArtifactType.DOWNLOAD:
            return presign_download
        return presign

    groups: dict[Callable[[list[str]], Awaitable[list[str] | None]], list[int]] = {}
    for index, artifact in enumerate(artifacts):
        groups.setdefault(mint_for(artifact), []).append(index)
    if len(groups) <= 1:
        return await next(iter(groups), presign)([artifact.uri for artifact in artifacts])
    urls: list[str | None] = [None] * len(artifacts)
    for mint, indices in groups.items():
        minted = await mint([artifacts[i].uri for i in indices])
        if minted is None:
            return None
        for index, url in zip(indices, minted, strict=True):
            urls[index] = url
    return cast(list[str], urls)


async def _file_infos_from_artifacts(artifacts: list[Artifact], *, artifact_type: ArtifactType) -> list[FileInfo]:
    """Build the API-shaped ``FileInfo`` list from a homogeneous batch of
    artifact rows (e.g. all DOWNLOAD or all RECORDING).

    Downloads use their persisted filename when present. Otherwise the filename
    is the URI basename. Checksum and modified_at come straight from the row.

    All artifacts in a single batch share the same organization (downloads /
    recordings are scoped to a run or browser session, which is scoped to an
    org), so the per-org URL TTL is resolved once and applied to every URL.

    The ``artifact_type`` is only used for the URL's informational query
    parameter — it does not affect the HMAC signature. Callers must pass rows
    of a single type so the URL hint is correct.
    """
    if not artifacts:
        return []
    organization_id = artifacts[0].organization_id
    expiry_seconds = await app.ARTIFACT_MANAGER.resolve_artifact_url_expiry_seconds(organization_id)
    _ = artifact_type  # kept for call-site compatibility; URL hint now sourced from the artifact row.
    infos: list[FileInfo] = []
    for artifact in artifacts:
        filename = artifact_filename_from_uri(artifact.uri)
        if artifact.artifact_type == ArtifactType.DOWNLOAD:
            filename = artifact.download_filename or filename
        url = await app.ARTIFACT_MANAGER.resolve_share_url(artifact, expiry_seconds=expiry_seconds)
        if url is None:
            continue
        infos.append(
            FileInfo(
                url=url,
                checksum=artifact.checksum,
                filename=filename,
                file_size=artifact.file_size,
                modified_at=artifact.modified_at or artifact.created_at,
                artifact_id=artifact.artifact_id,
            )
        )
    return infos


def artifact_filename_from_uri(uri: str | None) -> str:
    """Basename of an artifact URI without urlparse: "?" and "#" are legal in object-store keys.

    A local file URI percent-encodes its name (managed_file_uri), so only that scheme is decoded.
    """
    if not uri:
        return ""
    basename = uri.rsplit("/", 1)[-1]
    return unquote(basename) if uri.startswith("file://") else basename


def download_checksums_by_uri(artifacts: list[Artifact]) -> dict[str, str]:
    """URI -> SHA-256 for DOWNLOAD rows that carry one.

    A row is only written after its bytes land in storage, so a file whose checksum
    matches its row is already saved and the save loop can skip re-uploading it
    (SKY-14752). Rows without a checksum are omitted: they cannot vouch for content.
    """
    return {artifact.uri: artifact.checksum for artifact in artifacts if artifact.uri and artifact.checksum}


def is_download_timestamp_current(timestamp: datetime | None, attempt_started_at: datetime | None) -> bool:
    if attempt_started_at is None or timestamp is None:
        return True
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=UTC)
    if attempt_started_at.tzinfo is None:
        attempt_started_at = attempt_started_at.replace(tzinfo=UTC)
    return timestamp >= attempt_started_at


async def list_run_cell_downloads(
    *,
    organization_id: str,
    browser_session_id: str | None,
    run_id: str,
    attempt_started_at: datetime | None,
    task_id: str | None = None,
) -> dict[str, Artifact]:
    if attempt_started_at is None:
        # Legacy callers use None for both an initial attempt and a failed lookup.
        # Confirm the scope before authorizing cell files across attempts.
        _, attempt_number, started_at = await resolve_download_attempt(organization_id, run_id)
        if attempt_number > 1:
            if started_at is None:
                raise ValueError("Could not establish the browser cell download attempt")
            attempt_started_at = started_at
    artifacts = await app.DATABASE.artifacts.list_artifacts_for_run_by_type(
        run_id=run_id, organization_id=organization_id, artifact_type=ArtifactType.DOWNLOAD
    )
    return {
        artifact.uri: artifact
        for artifact in artifacts
        if artifact.browser_session_id
        and (browser_session_id is None or artifact.browser_session_id == browser_session_id)
        and (task_id is None or artifact.task_id == task_id)
        and is_browser_cell_download_artifact(artifact.artifact_id, artifact.uri)
        and is_download_timestamp_current(artifact.created_at, attempt_started_at)
    }


def is_cell_download_session(session: "PersistentBrowserSession | None") -> bool:
    return (
        session is not None
        and session.browser_vendor == "skyvern_sandbox"
        and urlsplit(session.upstream_cdp_url or "").path == BROWSER_CELL_DOWNLOAD_CDP_PATH
    )


async def scope_session_downloads(
    files: list[str] | None = None,
    *,
    organization_id: str | None,
    browser_session_id: str,
    run_id: str | None,
    attempt_started_at: datetime | None,
    cell_session: bool = False,
    include_partials: bool = False,
    raise_on_lookup_error: bool = False,
    storage: "BaseStorage | None" = None,
) -> tuple[list[str], dict[str, Artifact]]:
    """Scope registered cell downloads and retain legacy listings.

    Callers comparing snapshots can opt to distinguish an unknown result from an empty listing.
    """
    if files is None and not cell_session:
        if organization_id is None:
            return [], {}
        if storage is None:
            storage = app.STORAGE
        partials = (
            await storage.list_downloading_files_in_browser_session(
                organization_id=organization_id, browser_session_id=browser_session_id
            )
            if include_partials
            else []
        )
        files = await storage.list_downloaded_files_in_browser_session(
            organization_id=organization_id, browser_session_id=browser_session_id
        )
        files = files + partials

    candidates = {file for file in files or () if is_browser_cell_download_uri(file)}
    if files is not None and not candidates:
        return files if not cell_session else [], {}
    registered: dict[str, Artifact] = {}
    try:
        if organization_id and files is not None and not cell_session:
            session = await app.DATABASE.browser_sessions.get_persistent_browser_session(
                browser_session_id, organization_id
            )
            if session is not None:
                cell_session = is_cell_download_session(session)
                if not cell_session:
                    return files, {}
        if organization_id and run_id:
            registered = await list_run_cell_downloads(
                organization_id=organization_id,
                browser_session_id=browser_session_id,
                run_id=run_id,
                attempt_started_at=attempt_started_at,
            )
    except Exception as exc:
        if raise_on_lookup_error:
            raise
        LOG.warning(
            "Could not confirm cell download ownership",
            browser_session_id=browser_session_id,
            error_type=type(exc).__name__,
        )
    if files is None:
        return list(registered), registered
    return [file for file in files if file in registered or (not cell_session and file not in candidates)], registered


def dedupe_run_scoped_download_artifacts(
    artifacts: list[Artifact], attempt_started_at: datetime | None = None
) -> list[Artifact]:
    """Collapse the two representations of one persistent-session download in a run's DOWNLOAD set.

    A download can be registered both session-produced (``browser_session_id`` set — run-bound at
    insert, or claimed later) and run-scoped by the local save (``browser_session_id`` NULL); when both
    carry the same non-null checksum they are the same bytes, so drop the session-produced row and keep
    the run-scoped one as canonical. Pairing is one-for-one: a checksum with N run-scoped rows drops at
    most N session rows, so two legitimate same-content session downloads backed by a single run-scoped
    row keep one. Order is preserved; distinct/absent checksums, twinless session rows, and multiple
    run-scoped rows are all kept. Rows before the attempt cutoff pass through without pairing.
    A cell DOWNLOAD row identifies a complete logical download and is never checksum-paired.
    Run-scoped only — never call on a session listing.
    """
    run_scoped_checksums = Counter(
        a.checksum
        for a in artifacts
        if a.browser_session_id is None
        and a.checksum
        and is_download_timestamp_current(a.modified_at or a.created_at, attempt_started_at)
    )
    if not run_scoped_checksums:
        return artifacts
    kept: list[Artifact] = []
    for a in artifacts:
        if (
            a.browser_session_id is not None
            and not is_browser_cell_download_artifact(a.artifact_id, a.uri)
            and a.checksum
            and run_scoped_checksums[a.checksum] > 0
            and is_download_timestamp_current(a.modified_at or a.created_at, attempt_started_at)
        ):
            run_scoped_checksums[a.checksum] -= 1
            continue
        kept.append(a)
    return kept


async def _file_infos_from_download_artifacts(artifacts: list[Artifact]) -> list[FileInfo]:
    """Backward-compat alias for DOWNLOAD-typed callers.

    Forwards to :func:`_file_infos_from_artifacts` with the DOWNLOAD type so
    pre-existing import sites keep working without each having to thread the
    artifact_type through.
    """
    return await _file_infos_from_artifacts(
        [a for a in artifacts if not artifact_filename_from_uri(a.uri).endswith(BROWSER_DOWNLOADING_SUFFIX)],
        artifact_type=ArtifactType.DOWNLOAD,
    )


# TODO: This should be a part of the ArtifactType model
FILE_EXTENTSION_MAP: dict[ArtifactType, str] = {
    ArtifactType.RECORDING: "webm",
    ArtifactType.AUDIO: "webm",
    ArtifactType.SESSION_REPLAY: "mp4",
    ArtifactType.BROWSER_CONSOLE_LOG: "log",
    ArtifactType.SCREENSHOT_LLM: "png",
    ArtifactType.SCREENSHOT_ACTION: "png",
    ArtifactType.SCREENSHOT_PRE_SUBMIT: "png",
    ArtifactType.SCREENSHOT_FINAL: "png",
    ArtifactType.SKYVERN_LOG: "log",
    ArtifactType.SKYVERN_LOG_RAW: "json",
    ArtifactType.LLM_PROMPT: "txt",
    ArtifactType.LLM_REQUEST: "json",
    ArtifactType.LLM_RESPONSE: "json",
    ArtifactType.LLM_RESPONSE_PARSED: "json",
    ArtifactType.LLM_RESPONSE_RENDERED: "json",
    ArtifactType.VISIBLE_ELEMENTS_ID_CSS_MAP: "json",
    ArtifactType.VISIBLE_ELEMENTS_ID_FRAME_MAP: "json",
    ArtifactType.VISIBLE_ELEMENTS_TREE: "json",
    ArtifactType.VISIBLE_ELEMENTS_TREE_TRIMMED: "json",
    ArtifactType.VISIBLE_ELEMENTS_TREE_IN_PROMPT: "txt",
    ArtifactType.HTML_SCRAPE: "html",
    ArtifactType.HTML_ACTION: "html",
    ArtifactType.HTML_PRE_SUBMIT: "html",
    ArtifactType.TRACE: "zip",
    ArtifactType.HAR: "har",
    ArtifactType.HASHED_HREF_MAP: "json",
    # DEPRECATED: we're using CSS selector map now
    ArtifactType.VISIBLE_ELEMENTS_ID_XPATH_MAP: "json",
    ArtifactType.PDF: "pdf",
    ArtifactType.STEP_ARCHIVE: "zip",
    ArtifactType.TASK_ARCHIVE: "zip",
    ArtifactType.SEARCH_RESPONSE: "json",
    ArtifactType.BLOCK_INPUTS: "json",
}


@dataclass(frozen=True)
class StoredObjectVersion:
    size: int
    # Pins a later ranged read to the version this size was taken from.
    etag: str | None


@dataclass(frozen=True)
class DownloadParts:
    """A download too large for memory. parts must raise, not end, when the bytes do not match size and checksum."""

    size: int
    checksum: str
    parts: AsyncGenerator[bytes]


class BrowserSessionArtifactLookup(Protocol):
    """Returns one session's rows of one type, oldest first, or raises when they could not be read."""

    async def __call__(
        self, *, browser_session_id: str, organization_id: str, artifact_type: ArtifactType
    ) -> list[Artifact]: ...


class StoredObjectStream(Protocol):
    content_length: int

    def iter_chunks(self, chunk_size: int) -> AsyncIterator[bytes]: ...

    async def aclose(self) -> None: ...


class StoredObjectChangedError(Exception):
    """The stored object was replaced after it was sized for a ranged read."""


class StreamingArtifactStorage(ABC):
    """Storage that can serve an artifact's stored bytes in bounded chunks instead of one whole read."""

    @abstractmethod
    def can_stream_artifact(self, artifact: Artifact) -> bool:
        """Whether the artifact's content is its stored bytes unchanged, with no decoding after the read."""

    def can_verify_artifact(self, artifact: Artifact) -> bool:
        """Whether a content comparison may read the stored bytes through ``open_artifact_stream``."""
        return self.can_stream_artifact(artifact)

    @abstractmethod
    async def stat_artifact(self, artifact: Artifact) -> StoredObjectVersion | None:
        """The stored object's size and version, or None when it cannot be read."""

    @abstractmethod
    async def open_artifact_stream(
        self, artifact: Artifact, *, byte_range: tuple[int, int] | None = None, etag: str | None = None
    ) -> StoredObjectStream | None:
        """Open the stored bytes or their inclusive ``byte_range``, or return None when they cannot be read; with
        ``etag``, raises ``StoredObjectChangedError`` once the stored object is no longer that version."""


@dataclass(frozen=True)
class BrowserProfileSnapshot:
    directory: str
    encrypted: bool = False
    legacy_local_copy: bool = False
    version: str | None = None
    source_browser_type: str | None = None


class BaseStorage(ABC):
    # False when a URL from presign_managed_file keeps working for as long as the file exists.
    presigned_urls_expire = True
    # True when, with the keyring set, a browser session without artifact rows has no files, so storage is not listed.
    artifact_rows_are_complete = False

    @abstractmethod
    def build_uri(self, *, organization_id: str, artifact_id: str, step: Step, artifact_type: ArtifactType) -> str:
        pass

    @abstractmethod
    async def retrieve_global_workflows(self) -> list[str]:
        pass

    @abstractmethod
    def build_log_uri(
        self, *, organization_id: str, log_entity_type: LogEntityType, log_entity_id: str, artifact_type: ArtifactType
    ) -> str:
        pass

    @abstractmethod
    def build_thought_uri(
        self, *, organization_id: str, artifact_id: str, thought: Thought, artifact_type: ArtifactType
    ) -> str:
        pass

    @abstractmethod
    def build_task_v2_uri(
        self, *, organization_id: str, artifact_id: str, task_v2: TaskV2, artifact_type: ArtifactType
    ) -> str:
        pass

    @abstractmethod
    def build_workflow_run_block_uri(
        self,
        *,
        organization_id: str,
        artifact_id: str,
        workflow_run_block: WorkflowRunBlock,
        artifact_type: ArtifactType,
    ) -> str:
        pass

    @abstractmethod
    def build_ai_suggestion_uri(
        self, *, organization_id: str, artifact_id: str, ai_suggestion: AISuggestion, artifact_type: ArtifactType
    ) -> str:
        pass

    @abstractmethod
    def build_script_file_uri(
        self, *, organization_id: str, script_id: str, script_version: int, file_path: str
    ) -> str:
        pass

    @abstractmethod
    async def store_artifact(
        self,
        artifact: Artifact,
        data: bytes,
        supersede_queued_prefixes: bool = False,
        prefix_uri: str | None = None,
    ) -> None:
        # supersede_queued_prefixes marks a recording's finalize write and prefix_uri names the pre-finalize
        # key its per-step prefixes queued to (when the finalize renames the object, e.g. .webm -> .mp4).
        # Only the S3 backend serializes prefix vs finalize writes and acts on these; other backends ignore
        # them and just overwrite, so the stale-prefix-cannot-overwrite-the-finalized-object ordering
        # guarantee holds on S3 only (see store_artifact_prefix_from_path).
        pass

    @abstractmethod
    async def retrieve_artifact(self, artifact: Artifact) -> bytes | None:
        pass

    async def retrieve_artifact_to_path(self, artifact: Artifact, path: Path) -> bool:
        """Write the stored bytes to ``path``; False when they cannot be read. Backends that can stream override this."""
        data = await self.retrieve_artifact(artifact)
        if data is None:
            return False
        with local_disk_errors(Path(artifact.uri).name):
            await asyncio.to_thread(path.write_bytes, data)
        return True

    async def check_archived_uris(self, uris: list[str]) -> dict[str, bool]:
        """Check whether each URI points to an archived (non-retrievable) S3 object.

        Returns a mapping of URI -> True if the object is in GLACIER or DEEP_ARCHIVE without an unexpired restored copy.
        Default implementation returns False for all URIs (local/Azure storage is never archived).
        """
        return {uri: False for uri in uris}

    @abstractmethod
    async def get_share_link(self, artifact: Artifact) -> str | None:
        pass

    @abstractmethod
    async def get_share_links(self, artifacts: list[Artifact]) -> list[str] | None:
        pass

    @abstractmethod
    async def store_artifact_from_path(self, artifact: Artifact, path: str) -> None:
        pass

    async def store_artifact_prefix_from_path(self, artifact: Artifact, path: str, length: int) -> None:
        """Upload exactly the first ``length`` bytes of ``path`` (a snapshot of a still-growing file).

        The default reads that bounded prefix and delegates to ``store_artifact``; backends that can
        stream override this to avoid materializing the prefix in memory. The default buffers, so on
        local/GCS/Azure a per-step prefix is not serialized against the finalize write — only S3 orders
        them so a stale prefix cannot overwrite the finalized object.
        """
        with open(path, "rb") as f:
            data = f.read(length)
        await self.store_artifact(artifact, data)

    @abstractmethod
    async def save_streaming_file(self, organization_id: str, file_name: str) -> bool | None:
        """None/True means the frame was uploaded; False means a gate intentionally skipped it,
        so callers must not record a skipped frame as published."""

    async def blank_streaming_file(self, organization_id: str, file_name: str) -> None:
        """Write an empty file over the last live picture of a run that stores no recordings."""
        return None

    @abstractmethod
    async def get_streaming_file(self, organization_id: str, file_name: str) -> bytes | None:
        pass

    @abstractmethod
    async def store_browser_session(
        self,
        organization_id: str,
        workflow_permanent_id: str,
        directory: str,
        *,
        require_encryption: bool = False,
        source_browser_type: str | None = None,
    ) -> None:
        pass

    @abstractmethod
    async def retrieve_browser_session(self, organization_id: str, workflow_permanent_id: str) -> str | None:
        pass

    async def retrieve_browser_session_snapshot(
        self, organization_id: str, workflow_permanent_id: str
    ) -> BrowserProfileSnapshot | None:
        directory = await self.retrieve_browser_session(organization_id, workflow_permanent_id)
        return BrowserProfileSnapshot(directory) if directory is not None else None

    @abstractmethod
    async def delete_browser_session(self, organization_id: str, workflow_permanent_id: str) -> None:
        pass

    @abstractmethod
    async def store_browser_profile(
        self,
        organization_id: str,
        profile_id: str,
        directory: str,
        *,
        require_encryption: bool = False,
        confirm_creation: bool = False,
        source_browser_type: str | None = None,
    ) -> None:
        """Store a browser profile from a directory."""

    @abstractmethod
    async def retrieve_browser_profile(self, organization_id: str, profile_id: str) -> str | None:
        """Retrieve a browser profile to a temporary directory."""

    async def retrieve_browser_profile_snapshot(
        self, organization_id: str, profile_id: str, *, copy: bool = False
    ) -> BrowserProfileSnapshot | None:
        retrieve = self.retrieve_browser_profile_copy if copy else self.retrieve_browser_profile
        directory = await retrieve(organization_id, profile_id)
        return BrowserProfileSnapshot(directory) if directory is not None else None

    async def retrieve_browser_profile_copy(self, organization_id: str, profile_id: str) -> str | None:
        """A working copy that a browser can change without touching the stored profile."""
        return await self.retrieve_browser_profile(organization_id, profile_id)

    async def browser_profile_exists(self, organization_id: str, profile_id: str) -> bool:
        """Whether a stored profile archive exists (has content). Non-destructive probe — some backends
        (local) return the live directory, not a temp copy, so this must never delete what it finds.
        Backends with a cheap existence check (S3 head, local stat) override this.
        ponytail: for object backends this may download a temp copy; acceptable — only opt-in seed
        workflows reach it, and correctness (never deleting real state) beats saving one download."""
        return bool(await self.retrieve_browser_profile(organization_id, profile_id))

    async def get_browser_profile_etag(
        self, organization_id: str, profile_id: str, *, encrypted: bool | None = None
    ) -> str | None:
        """Return the current winning archive's version for comparison at write-back.

        An explicit `encrypted` value describes the seed whose version is known. Compare
        against the current object regardless of representation, since it may have migrated.
        """
        return None

    @abstractmethod
    async def delete_browser_profile(self, organization_id: str, profile_id: str, hard_delete: bool = False) -> None:
        """Delete a stored browser profile. Best-effort: a missing object is not an error.
        hard_delete purges all object versions (true erasure); only S3 bucket-versioning distinguishes it."""

    @abstractmethod
    async def list_downloaded_files_in_browser_session(
        self, organization_id: str, browser_session_id: str
    ) -> list[str]:
        pass

    @abstractmethod
    async def list_downloading_files_in_browser_session(
        self, organization_id: str, browser_session_id: str
    ) -> list[str]:
        pass

    @abstractmethod
    async def get_shared_downloaded_files_in_browser_session(
        self,
        organization_id: str,
        browser_session_id: str,
        *,
        artifact_lookup: BrowserSessionArtifactLookup | None = None,
    ) -> list[FileInfo]:
        """The lookup uses rows the caller already read. Without it, storage reads the rows itself."""

    @abstractmethod
    async def get_shared_recordings_in_browser_session(
        self,
        organization_id: str,
        browser_session_id: str,
        *,
        artifact_lookup: BrowserSessionArtifactLookup | None = None,
    ) -> list[FileInfo]:
        pass

    @abstractmethod
    async def save_downloaded_files(
        self,
        organization_id: str,
        run_id: str | None,
        *,
        attempt_number: int | None = None,
        files: Mapping[str, str] | None = None,
    ) -> None:
        """Raises DownloadSaveIncompleteError after the loop when any file could not be fully
        saved and registered; every other file already is when it raises, so the save is
        retryable-incomplete. ``files`` (run-file name to local path) saves those files instead of
        the top of the download directory (``downloads_to_save``)."""

    def get_downloaded_file_signature_aliases(self, file_info: FileInfo) -> list[DownloadedFileSignature]:
        return []

    async def get_current_attempt_downloaded_files(self, organization_id: str, run_id: str | None) -> list[FileInfo]:
        started_at = await get_download_retry_started_at(organization_id, run_id)
        files = await self.get_downloaded_files(
            organization_id=organization_id, run_id=run_id, attempt_started_at=started_at
        )
        return [file_info for file_info in files if is_download_timestamp_current(file_info.modified_at, started_at)]

    @abstractmethod
    async def get_downloaded_files(
        self, organization_id: str, run_id: str | None, attempt_started_at: datetime | None = None
    ) -> list[FileInfo]:
        pass

    async def upload_managed_file_from_path(self, *, uri: str, file_path: str) -> None:
        # Same client as before the move, on every backend: self-hosted installs on local storage keep uploading.
        await app.WORKFLOW_CONTEXT_MANAGER.aws_client.upload_file_from_path(uri=uri, file_path=file_path)

    @abstractmethod
    async def save_legacy_file(
        self, *, organization_id: str, filename: str, fileObj: BinaryIO
    ) -> tuple[str, str] | None:
        pass

    @abstractmethod
    async def delete_legacy_file(self, *, organization_id: str, uri: str) -> None:
        """Delete an uploaded file's bytes.

        Implementations must run ``assert_managed_file_access`` first: the URI reaches here
        from a stored row, and this is the last place a row that points outside the
        organization's prefix can be stopped from deleting another tenant's object. Raises
        PermissionError when the URI is out of bounds.
        """

    @abstractmethod
    async def sync_browser_session_file(
        self,
        organization_id: str,
        browser_session_id: str,
        artifact_type: str,
        local_file_path: str,
        remote_path: str,
        date: str | None = None,
        recording_finalized_at: datetime | None = None,
        producer_run_id: str | None = None,
    ) -> str | None:
        """The stored file's URI, or None when the organization stores no files of this kind."""

    @abstractmethod
    async def delete_browser_session_file(
        self,
        organization_id: str,
        browser_session_id: str,
        artifact_type: str,
        remote_path: str,
        date: str | None = None,
    ) -> None:
        pass

    @abstractmethod
    async def browser_session_file_exists(
        self,
        organization_id: str,
        browser_session_id: str,
        artifact_type: str,
        remote_path: str,
        date: str | None = None,
    ) -> bool:
        pass

    def manages_local_file_uri(self, uri: str, organization_id: str) -> bool:
        """Whether this backend stores the file:// ``uri`` for ``organization_id``.

        Only a backend that writes file:// URIs can answer yes, so the default is no.
        """
        return False

    @abstractmethod
    def assert_managed_file_access(self, uri: str, organization_id: str) -> None:
        """Raise unless this backend owns ``uri`` for ``organization_id``.

        Callers read a clean return as proof of ownership, so the default has to refuse: a backend
        that forgets to override this would otherwise claim every URI in the system.
        """
        raise PermissionError(f"No permission to access storage URI: {uri}")

    @abstractmethod
    async def download_managed_file(self, uri: str, organization_id: str) -> bytes | None:
        pass

    async def managed_file_size(self, uri: str, organization_id: str) -> int | None:
        """Size in bytes of a managed file read from metadata alone, or None when the backend cannot tell."""
        return None

    async def read_managed_file_head(self, uri: str, organization_id: str, length: int) -> bytes | None:
        """The first ``length`` bytes of a managed file from a ranged read. None when this backend has none."""
        self.assert_managed_file_access(uri, organization_id)
        return None

    async def presign_managed_file(
        self,
        uri: str,
        organization_id: str,
        *,
        expiry_seconds: int,
        inline_content_type: str,
    ) -> str | None:
        """A browser URL that serves a managed file inline as ``inline_content_type``. None when this
        backend cannot mint one."""
        self.assert_managed_file_access(uri, organization_id)
        return None

    @abstractmethod
    async def file_exists(self, uri: str) -> bool:
        pass

    @property
    @abstractmethod
    def storage_type(self) -> str:
        pass

import asyncio
import hashlib
import io
import os
import re
import threading
import uuid
import zipfile
from collections.abc import Awaitable, Callable, Mapping
from contextlib import aclosing
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from functools import partial
from pathlib import Path
from typing import BinaryIO, cast

import structlog
import zstandard as zstd
from anyio import CancelScope, CapacityLimiter, to_thread
from anyio.lowlevel import RunVar
from botocore.exceptions import ClientError

from skyvern.config import settings
from skyvern.constants import (
    BROWSER_CELL_DOWNLOAD_URI_SEGMENT,
    BROWSER_DOWNLOADING_SUFFIX,
    DOWNLOAD_FILE_PREFIX,
)
from skyvern.exceptions import DownloadSaveIncompleteError
from skyvern.forge import app
from skyvern.forge.sdk.api.aws import (
    AsyncAWSClient,
    S3ObjectStream,
    S3StorageClass,
    S3Uri,
    _recording_content_type,
    s3_object_info_if_exists,
)
from skyvern.forge.sdk.api.files import (
    calculate_sha256_for_file,
    calculate_sha256_in_thread,
    downloads_to_save,
    dump_download_visibility_inputs,
    get_download_dir,
    get_skyvern_temp_dir,
)
from skyvern.forge.sdk.artifact.download_save_budget import extend_download_save_timeout
from skyvern.forge.sdk.artifact.models import Artifact, ArtifactType, LogEntityType
from skyvern.forge.sdk.artifact.signing import (
    ARTIFACT_URL_EXPIRY_SECONDS_MIN,
    SENSITIVE_ARTIFACT_URL_EXPIRY_SECONDS,
    artifact_url_expiry_seconds_for_type,
    parse_keyring,
    scoped_s3_artifact_fallback,
    sign_s3_artifact_fallback_url,
)
from skyvern.forge.sdk.artifact.storage.base import (
    FILE_EXTENTSION_MAP,
    BaseStorage,
    BrowserProfileSnapshot,
    BrowserSessionArtifactLookup,
    DownloadParts,
    StoredObjectChangedError,
    StoredObjectVersion,
    StreamingArtifactStorage,
    _file_infos_from_artifacts,
    _file_infos_from_download_artifacts,
    dedupe_run_scoped_download_artifacts,
    download_checksums_by_uri,
    key_is_org_scoped,
    presign_with_sensitive_cap,
    resolve_download_attempt_fail_open,
)
from skyvern.forge.sdk.artifact.storage.bounded_file import BoundedFileReader
from skyvern.forge.sdk.artifact.storage.browser_profile_archive import (
    WORKFLOW_SESSION_ENCRYPTION_PURPOSE,
    find_profile_object,
    profile_archive_uris,
    profile_writer_options,
    retrieve_remote_profile,
    store_remote_profile,
    workflow_session_archive_uris,
)
from skyvern.forge.sdk.artifact.storage.run_recording_clips import (
    RUN_RECORDING_CLIPS_SYNC_TIMEOUT_SECONDS,
    RUN_RECORDING_PATH_SEGMENT,
    sync_run_recording_clips,
)
from skyvern.forge.sdk.artifact.storage.unique_pdfs import settle
from skyvern.forge.sdk.artifact.utils import (
    browser_cell_download_artifact_id,
    is_browser_cell_download_artifact,
    is_browser_cell_download_uri,
    replace_file_extension,
)
from skyvern.forge.sdk.models import Step
from skyvern.forge.sdk.schemas.ai_suggestions import AISuggestion
from skyvern.forge.sdk.schemas.files import FileInfo
from skyvern.forge.sdk.schemas.task_v2 import TaskV2, Thought
from skyvern.forge.sdk.schemas.workflow_runs import WorkflowRunBlock
from skyvern.utils.script_file_paths import build_script_file_storage_uri
from skyvern.webeye.video_utils import prepare_recording_for_upload

LOG = structlog.get_logger()


S3_ZSTD_COMPRESSED_SUFFIX = ".zst"
_ZIP_READ_BLOCK_BYTES = 1024 * 1024
_ZIP_TAIL_BYTES = 8 * 1024
_ZIP_LOCAL_HEADER_MAX_BYTES = 30 + 2 * 65535
_ZIP_THREAD_LIMITER: RunVar[CapacityLimiter] = RunVar("s3_zip_thread_limiter")
_STRONG_ETAG = re.compile(r'"[^"\r\n]*"')
_RESTORED_UNTIL = re.compile(r'ongoing-request="false", expiry-date="([^"]+)"')


def _archive_thread_limiter() -> CapacityLimiter:
    limiter = _ZIP_THREAD_LIMITER.get(None)
    if limiter is None:
        limiter = CapacityLimiter(40)
        _ZIP_THREAD_LIMITER.set(limiter)
    return limiter


class _ArchiveReadError(Exception):
    pass


class _S3ZipReader(io.RawIOBase):
    def __init__(self, client: AsyncAWSClient, uri: str, size: int, etag: str) -> None:
        super().__init__()
        self._client = client
        self._uri = uri
        self._size = size
        self._etag = etag
        self._position = 0
        self._tail_start = max(0, size - _ZIP_TAIL_BYTES)
        self._tail: bytes | None = None
        self._member_start = self._member_end = 0
        self._block_start = 0
        self._block = b""
        self._loop = asyncio.get_running_loop()
        self._stop = threading.Event()
        self._started = threading.Event()
        self._active_read: asyncio.Task | None = None

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._position

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_CUR:
            offset += self._position
        elif whence == io.SEEK_END:
            offset += self._size
        elif whence != io.SEEK_SET:
            raise ValueError("invalid seek origin")
        if offset < 0:
            raise OSError("seek before start of archive")
        self._position = offset
        return offset

    def read(self, size: int = -1) -> bytes:
        if self._stop.is_set():
            raise asyncio.CancelledError
        stop = self._size if size < 0 else min(self._size, self._position + size)
        result = io.BytesIO()
        while self._position < stop:
            start = self._position
            if start >= self._tail_start:
                # The ordinary central directory and footer often fit in one suffix read.
                if self._tail is None:
                    self._tail = self._read_from_worker(self._tail_start, self._size - 1)
                end = stop
                result.write(self._tail[start - self._tail_start : end - self._tail_start])
            elif self._member_start <= start < self._member_end:
                block_end = self._block_start + len(self._block)
                if not self._block_start <= start < block_end:
                    block_end = min(start + _ZIP_READ_BLOCK_BYTES, self._member_end, self._tail_start)
                    # Release the previous input block before fetching its replacement.
                    self._block = b""
                    self._block = self._read_from_worker(start, block_end - 1)
                    self._block_start = start
                end = min(stop, block_end)
                result.write(self._block[start - self._block_start : end - self._block_start])
            else:
                end = min(stop, start + _ZIP_READ_BLOCK_BYTES, self._tail_start)
                result.write(self._read_from_worker(start, end - 1))
            self._position = end
        return result.getvalue()

    def _read_from_worker(self, start: int, end: int) -> bytes:
        return asyncio.run_coroutine_threadsafe(self._fetch_range(start, end), self._loop).result()

    async def _fetch_range(self, start: int, end: int) -> bytes:
        if self._stop.is_set():
            raise asyncio.CancelledError
        self._active_read = asyncio.current_task()
        expected = end - start + 1
        try:
            stream = await self._client.open_download_stream(self._uri, byte_range=(start, end), if_match=self._etag)
            async with aclosing(stream):
                if (
                    stream.status != 206
                    or stream.content_range != f"bytes {start}-{end}/{self._size}"
                    or stream.content_length != expected
                    or stream.etag != self._etag
                ):
                    raise _ArchiveReadError("Unexpected archive range response metadata")
                data = bytearray()
                async for chunk in stream.iter_chunks(64 * 1024):
                    if len(data) + len(chunk) > expected:
                        raise _ArchiveReadError("Archive range exceeded its declared length")
                    data.extend(chunk)
                if len(data) != expected:
                    raise _ArchiveReadError("Incomplete archive range")
                return bytes(data)
        except Exception as exc:
            raise _ArchiveReadError from exc
        finally:
            self._active_read = None

    def _extract_member(self, name: str) -> bytes:
        self._started.set()
        if self._stop.is_set():
            raise asyncio.CancelledError
        with self, zipfile.ZipFile(self) as archive, io.BytesIO() as output:
            entry = archive.getinfo(name)
            self._member_start = entry.header_offset
            next_header = min(
                (item.header_offset for item in archive.infolist() if item.header_offset > entry.header_offset),
                default=archive.start_dir,
            )
            # Local filenames and extra fields each have a 16-bit length. The local extra field can differ from entry.extra.
            self._member_end = min(
                self._size,
                archive.start_dir,
                next_header,
                entry.header_offset + entry.compress_size + _ZIP_LOCAL_HEADER_MAX_BYTES,
            )
            with archive.open(entry) as member:
                while not self._stop.is_set():
                    chunk = member.read(_ZIP_READ_BLOCK_BYTES)
                    if not chunk:
                        return output.getvalue()
                    output.write(chunk)
        raise asyncio.CancelledError

    async def extract(self, name: str) -> bytes:
        # ZIP workers wait on S3. Keep that queue separate from other AnyIO work and asyncio DNS.
        worker = asyncio.create_task(to_thread.run_sync(self._extract_member, name, limiter=_archive_thread_limiter()))
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            self._stop.set()
            if not self._started.is_set():
                # Cancel a waiter on the thread limiter without delaying behind unrelated reads.
                worker.cancel()
            elif self._active_read is not None:
                self._active_read.cancel()
            with CancelScope(shield=True):
                await settle(worker)
            raise


def _safe_get_file_size(path: str) -> int | None:
    try:
        return os.path.getsize(path)
    except OSError:
        LOG.warning("Failed to get file size", path=path, exc_info=True)
        return None


def empty_read_decision(
    *,
    download_row_count: int | None,
    rows_lookup_failed: bool,
    skip_fired: bool,
    rows_present_but_unresolvable: bool,
    listed: bool,
) -> dict[str, int | bool | str | None]:
    """Why a downloads read came back empty, from counts alone — never a listing."""
    if rows_lookup_failed:
        cause = "row_lookup_failed"
    elif rows_present_but_unresolvable:
        cause = "rows_present_but_unresolvable"
    elif skip_fired:
        cause = "listing_skipped_zero_rows"
    elif download_row_count is None:
        cause = "listed_rows_unqueried"
    else:
        cause = "listed_and_empty"
    return {
        "download_row_count": download_row_count,
        "rows_lookup_failed": rows_lookup_failed,
        "skip_fired": skip_fired,
        "rows_present_but_unresolvable": rows_present_but_unresolvable,
        "listed": listed,
        "empty_read_cause": cause,
    }


def _uses_api_run_download_fallback() -> bool:
    return settings.INFRA_PROVIDER == "standalone" or settings.SKYVERN_STORAGE_TYPE == "s3cloud"


def _s3_download_object_signature(uri: str) -> str:
    return f"s3-object:{hashlib.sha256(uri.encode()).hexdigest()}"


class S3Storage(BaseStorage, StreamingArtifactStorage):
    artifact_rows_are_complete = True
    _PATH_VERSION = "v1"
    # Caps concurrent head_object calls from S3 listing reads. /browser_sessions/history fans out over up to 100
    # sessions at once, so the semaphore lives on the instance and every listing call on it shares one cap.
    _LEGACY_LISTING_HEAD_CONCURRENCY = 32

    def __init__(self, bucket: str | None = None, endpoint_url: str | None = None) -> None:
        self.async_client = AsyncAWSClient(endpoint_url=endpoint_url)
        self.bucket = bucket or settings.AWS_S3_BUCKET_ARTIFACTS
        # asyncio.Semaphore is event-loop-bound; constructing it eagerly is
        # safe in 3.10+ (binds lazily on first acquire). The forge/cloud apps
        # run a single asyncio loop, so one instance-level semaphore is
        # enough to enforce a request-wide cap across the outer fanout.
        self._head_object_semaphore = asyncio.Semaphore(self._LEGACY_LISTING_HEAD_CONCURRENCY)

    def build_uri(self, *, organization_id: str, artifact_id: str, step: Step, artifact_type: ArtifactType) -> str:
        file_ext = FILE_EXTENTSION_MAP[artifact_type]
        if artifact_type == ArtifactType.HAR:
            file_ext = f"{file_ext}{S3_ZSTD_COMPRESSED_SUFFIX}"

        return f"{self._build_base_uri(organization_id)}/{step.task_id}/{step.order:02d}_{step.retry_index}_{step.step_id}/{datetime.utcnow().isoformat()}_{artifact_id}_{artifact_type}.{file_ext}"

    async def retrieve_global_workflows(self) -> list[str]:
        uri = f"s3://{self.bucket}/{settings.ENV}/global_workflows.txt"
        data = await self.async_client.download_file(uri, log_exception=False)
        if not data:
            return []
        return [line.strip() for line in data.decode("utf-8").split("\n") if line.strip()]

    def _build_base_uri(self, organization_id: str) -> str:
        return f"s3://{self.bucket}/{self._PATH_VERSION}/{settings.ENV}/{organization_id}"

    def build_log_uri(
        self, *, organization_id: str, log_entity_type: LogEntityType, log_entity_id: str, artifact_type: ArtifactType
    ) -> str:
        file_ext = FILE_EXTENTSION_MAP[artifact_type]
        return f"{self._build_base_uri(organization_id)}/logs/{log_entity_type}/{log_entity_id}/{datetime.utcnow().isoformat()}_{artifact_type}.{file_ext}"

    def build_thought_uri(
        self, *, organization_id: str, artifact_id: str, thought: Thought, artifact_type: ArtifactType
    ) -> str:
        file_ext = FILE_EXTENTSION_MAP[artifact_type]
        return f"{self._build_base_uri(organization_id)}/observers/{thought.observer_cruise_id}/{thought.observer_thought_id}/{datetime.utcnow().isoformat()}_{artifact_id}_{artifact_type}.{file_ext}"

    def build_task_v2_uri(
        self, *, organization_id: str, artifact_id: str, task_v2: TaskV2, artifact_type: ArtifactType
    ) -> str:
        file_ext = FILE_EXTENTSION_MAP[artifact_type]
        return f"{self._build_base_uri(organization_id)}/observers/{task_v2.observer_cruise_id}/{datetime.utcnow().isoformat()}_{artifact_id}_{artifact_type}.{file_ext}"

    def build_workflow_run_block_uri(
        self,
        *,
        organization_id: str,
        artifact_id: str,
        workflow_run_block: WorkflowRunBlock,
        artifact_type: ArtifactType,
    ) -> str:
        file_ext = FILE_EXTENTSION_MAP[artifact_type]
        return f"{self._build_base_uri(organization_id)}/workflow_runs/{workflow_run_block.workflow_run_id}/{workflow_run_block.workflow_run_block_id}/{datetime.utcnow().isoformat()}_{artifact_id}_{artifact_type}.{file_ext}"

    def build_ai_suggestion_uri(
        self, *, organization_id: str, artifact_id: str, ai_suggestion: AISuggestion, artifact_type: ArtifactType
    ) -> str:
        file_ext = FILE_EXTENTSION_MAP[artifact_type]
        return f"{self._build_base_uri(organization_id)}/ai_suggestions/{ai_suggestion.ai_suggestion_id}/{datetime.utcnow().isoformat()}_{artifact_id}_{artifact_type}.{file_ext}"

    def build_script_file_uri(
        self, *, organization_id: str, script_id: str, script_version: int, file_path: str
    ) -> str:
        """Build the S3 URI for a script file.

        Args:
            organization_id: The organization ID
            script_id: The script ID
            script_version: The script version
            file_path: The file path relative to script root

        Returns:
            The S3 URI for the script file
        """
        return build_script_file_storage_uri(
            self._build_base_uri(organization_id),
            script_id=script_id,
            script_version=script_version,
            file_path=file_path,
        )

    async def store_artifact(
        self,
        artifact: Artifact,
        data: bytes,
        supersede_queued_prefixes: bool = False,
        prefix_uri: str | None = None,
    ) -> None:
        # We compress HAR files with zstd level 3 to reduce storage size.
        # HARs are easily compressible because they are mostly JSON.
        # Other artifacts are not compressed because they are not easily compressible.
        uri = artifact.uri
        if uri.endswith(S3_ZSTD_COMPRESSED_SUFFIX):
            cctx = zstd.ZstdCompressor(level=3)
            data = cctx.compress(data)

        sc = await self._get_storage_class_for_org(artifact.organization_id, self.bucket, len(data))
        LOG.debug(
            "Storing artifact",
            artifact_id=artifact.artifact_id,
            organization_id=artifact.organization_id,
            uri=uri,
            storage_class=sc,
        )
        # A recording's per-step prefixes stream to the key they were registered under, and its terminal
        # finalize must serialize against them so a stale detached prefix can never overwrite the finalized
        # object. The finalize can rename the object (.webm prefixes -> .mp4 terminal), so serialize on the
        # key the prefixes actually queued to (prefix_uri when the finalize renamed, else this uri); the
        # terminal still writes `uri`. supersede_queued_prefixes (the finalize) additionally skips prefixes
        # still queued behind the active transfer.
        serialize_key = (prefix_uri or uri) if artifact.artifact_type == ArtifactType.RECORDING else None
        if supersede_queued_prefixes and serialize_key is not None:
            # Terminal finalize does a full replacement that can rewrite earlier bytes, so any Phase 2
            # compose base cached for this key is now stale and must not seed a later copy.
            self.async_client.forget_compose_state(serialize_key)
        await self.async_client.upload_file(
            uri,
            data,
            storage_class=sc,
            serialize_key=serialize_key,
            supersede_queued=supersede_queued_prefixes,
            content_type=_recording_content_type(uri) if artifact.artifact_type == ArtifactType.RECORDING else None,
        )

    async def _get_storage_class_for_org(
        self,
        organization_id: str,
        bucket: str,
        object_size_bytes: int | None = None,
    ) -> S3StorageClass:
        return S3StorageClass.STANDARD

    def can_stream_artifact(self, artifact: Artifact) -> bool:
        # retrieve_artifact decompresses a zstd HAR and extracts a bundle member from its archive after the read.
        return not artifact.bundle_key and not artifact.uri.endswith(S3_ZSTD_COMPRESSED_SUFFIX)

    async def stat_artifact(self, artifact: Artifact) -> StoredObjectVersion | None:
        try:
            info = await self.async_client.get_object_info(artifact.uri)
        except Exception as e:
            self.async_client.log_download_failure(e, artifact.uri)
            return None
        return StoredObjectVersion(size=info["ContentLength"], etag=info.get("ETag"))

    async def open_artifact_stream(
        self, artifact: Artifact, *, byte_range: tuple[int, int] | None = None, etag: str | None = None
    ) -> S3ObjectStream | None:
        try:
            return await self.async_client.open_download_stream(artifact.uri, byte_range=byte_range, if_match=etag)
        except Exception as e:
            if etag is not None and self.async_client._error_code(e) == "PreconditionFailed":
                raise StoredObjectChangedError(artifact.uri) from e
            self.async_client.log_download_failure(e, artifact.uri)
            return None

    async def _retrieve_zip_member(self, uri: str, bundle_key: str) -> bytes | None:
        try:
            info = await self.async_client.get_object_info(uri)
            size, etag = info.get("ContentLength"), info.get("ETag")
            if size == 0:
                return b""
            if not isinstance(size, int) or size < 0 or not isinstance(etag, str) or not _STRONG_ETAG.fullmatch(etag):
                raise _ArchiveReadError("Archive size or strong ETag unavailable")
        except Exception as exc:
            raise _ArchiveReadError from exc
        return await _S3ZipReader(self.async_client, uri, size, etag).extract(bundle_key)

    async def retrieve_artifact(self, artifact: Artifact) -> bytes | None:
        if is_browser_cell_download_artifact(artifact.artifact_id, artifact.uri):
            self.assert_managed_file_access(artifact.uri, artifact.organization_id)
            return await self.async_client.download_file(artifact.uri)
        compressed = artifact.uri.endswith(S3_ZSTD_COMPRESSED_SUFFIX)
        try:
            if artifact.bundle_key and not compressed:
                return await self._retrieve_zip_member(artifact.uri, artifact.bundle_key)
            data = await self.async_client.download_file(artifact.uri)
            if data and compressed:
                data = zstd.ZstdDecompressor().decompress(data)
            if data and artifact.bundle_key:
                with zipfile.ZipFile(io.BytesIO(data)) as zf:
                    return zf.read(artifact.bundle_key)
            return data
        except (KeyError, zipfile.BadZipFile):
            LOG.warning(
                "Failed to extract entry from archive",
                bundle_key=artifact.bundle_key,
                artifact_id=artifact.artifact_id,
            )
            return None
        except _ArchiveReadError as exc:
            cause = exc.__cause__
            self.async_client.log_download_failure(cause if isinstance(cause, Exception) else exc, artifact.uri)
            return None

    async def retrieve_artifact_to_path(self, artifact: Artifact, path: Path) -> bool:
        if not is_browser_cell_download_artifact(artifact.artifact_id, artifact.uri):
            return await super().retrieve_artifact_to_path(artifact, path)
        self.assert_managed_file_access(artifact.uri, artifact.organization_id)
        return await self.async_client.download_file_to_path(artifact.uri, path)

    async def check_archived_uris(self, uris: list[str]) -> dict[str, bool]:
        if not uris:
            return {}

        async def _check(uri: str) -> tuple[str, bool]:
            async with self._head_object_semaphore:
                try:
                    info = await self.async_client.get_object_info(uri)
                except ClientError as exc:
                    LOG.warning(
                        "head_object failed; assuming not archived",
                        uri=uri,
                        error_code=exc.response.get("Error", {}).get("Code"),
                    )
                    return uri, False
            sc = info.get("StorageClass", S3StorageClass.STANDARD)
            if sc not in (S3StorageClass.GLACIER, S3StorageClass.DEEP_ARCHIVE):
                return uri, False
            # A restored object keeps its archive storage class; only Restore tells that it can be read, and until when.
            until = _RESTORED_UNTIL.search(info.get("Restore") or "")
            return uri, until is None or parsedate_to_datetime(until[1]) <= datetime.now(timezone.utc)

        pairs = await asyncio.gather(*[_check(uri) for uri in uris])
        return dict(pairs)

    async def get_share_link(self, artifact: Artifact) -> str | None:
        share_urls = await self.get_share_links([artifact])
        return share_urls[0] if share_urls else None

    async def get_share_links(self, artifacts: list[Artifact]) -> list[str] | None:
        if settings.SKYVERN_STORAGE_TYPE == "s3cloud":
            # A missing cloud signing key must not switch customer delivery back to direct S3.
            return None
        return await presign_with_sensitive_cap(
            artifacts,
            presign=self.async_client.create_presigned_urls,
            presign_sensitive=lambda uris: self.async_client.create_presigned_urls(
                uris, expires_in=min(settings.PRESIGNED_URL_EXPIRATION, SENSITIVE_ARTIFACT_URL_EXPIRY_SECONDS)
            ),
            presign_download=lambda uris: self.async_client.create_presigned_urls(
                uris, attachment_filenames=[None] * len(uris)
            ),
        )

    async def store_artifact_from_path(self, artifact: Artifact, path: str) -> None:
        sc = await self._get_storage_class_for_org(artifact.organization_id, self.bucket, os.path.getsize(path))
        LOG.debug(
            "Storing artifact from path",
            artifact_id=artifact.artifact_id,
            organization_id=artifact.organization_id,
            uri=artifact.uri,
            storage_class=sc,
            path=path,
        )
        await self.async_client.upload_file_from_path(artifact.uri, path, storage_class=sc)

    async def store_artifact_prefix_from_path(self, artifact: Artifact, path: str, length: int) -> None:
        # A compressed-suffix URI must be compressed in full (HAR only); recordings never use it, so
        # fall back to the buffered default rather than stream a raw prefix under a .zst key.
        if artifact.uri.endswith(S3_ZSTD_COMPRESSED_SUFFIX):
            await super().store_artifact_prefix_from_path(artifact, path, length)
            return
        sc = await self._get_storage_class_for_org(artifact.organization_id, self.bucket, length)
        LOG.debug(
            "Streaming artifact prefix from path",
            artifact_id=artifact.artifact_id,
            organization_id=artifact.organization_id,
            uri=artifact.uri,
            storage_class=sc,
            path=path,
            length=length,
        )
        # Phase 2 (SKY-15288): when enabled, advance the recording object in place by copying the already
        # uploaded prefix server-side and uploading only the new tail. The compose method owns the whole
        # step — including the Phase 1 full-prefix fallback for unsupported steps — inside ONE serialized
        # write slot, so a later step can never interleave between a failed compose and its fallback.
        if settings.RECORDING_INCREMENTAL_COMPOSE_ENABLED and artifact.artifact_type == ArtifactType.RECORDING:
            await self.async_client.store_recording_prefix(
                artifact.uri, path, length, storage_class=sc, serialize_key=artifact.uri
            )
            return

        # Feature off (or non-recording): the exact Phase 1 path — hand the reader's lifetime to
        # upload_file_stream: the transfer can be detached on caller cancel and keep reading, so it must
        # close the reader only after the real transfer finishes.
        reader = BoundedFileReader(path, length)
        # serialize_key fences this prefix ahead of the terminal write to the same uri (see store_artifact).
        rec_ct = _recording_content_type(artifact.uri) if artifact.artifact_type == ArtifactType.RECORDING else None
        await self.async_client.upload_file_stream(
            artifact.uri,
            cast(BinaryIO, reader),
            storage_class=sc,
            close_file_obj=True,
            serialize_key=artifact.uri,
            content_type=rec_ct,
        )

    async def save_streaming_file(self, organization_id: str, file_name: str) -> bool | None:
        from_path = f"{get_skyvern_temp_dir()}/{organization_id}/{file_name}"
        to_path = f"s3://{settings.AWS_S3_BUCKET_SCREENSHOTS}/{settings.ENV}/{organization_id}/{file_name}"
        sc = await self._get_storage_class_for_org(organization_id, settings.AWS_S3_BUCKET_SCREENSHOTS)
        LOG.debug(
            "Saving streaming file",
            organization_id=organization_id,
            file_name=file_name,
            from_path=from_path,
            to_path=to_path,
            storage_class=sc,
        )
        await self.async_client.upload_file_from_path(to_path, from_path, storage_class=sc)
        return None

    async def get_streaming_file(self, organization_id: str, file_name: str, use_default: bool = True) -> bytes | None:
        path = f"s3://{settings.AWS_S3_BUCKET_SCREENSHOTS}/{settings.ENV}/{organization_id}/{file_name}"
        return await self.async_client.download_file(path, log_exception=False)

    @staticmethod
    def _workflow_session_uris(organization_id: str, storage_key: str) -> tuple[str, str]:
        base = f"s3://{settings.AWS_S3_BUCKET_BROWSER_SESSIONS}/{settings.ENV}"
        return workflow_session_archive_uris(base, organization_id, storage_key)

    async def store_browser_session(
        self,
        organization_id: str,
        workflow_permanent_id: str,
        directory: str,
        *,
        require_encryption: bool = False,
        strict_traversal: bool = False,
        source_browser_type: str | None = None,
    ) -> None:
        sc = await self._get_storage_class_for_org(organization_id, settings.AWS_S3_BUCKET_BROWSER_SESSIONS)
        await store_remote_profile(
            self._workflow_session_uris(organization_id, workflow_permanent_id),
            organization_id,
            workflow_permanent_id,
            directory,
            stat=self._profile_object_info,
            upload=partial(self.async_client.upload_file_from_path, storage_class=sc, raise_exception=True),
            delete=partial(self.async_client.delete_file, raise_on_error=True),
            require_encryption=require_encryption,
            strict_traversal=strict_traversal,
            purpose=WORKFLOW_SESSION_ENCRYPTION_PURPOSE,
            **profile_writer_options(source_browser_type),
        )

    async def retrieve_browser_session(self, organization_id: str, workflow_permanent_id: str) -> str | None:
        snapshot = await self.retrieve_browser_session_snapshot(organization_id, workflow_permanent_id)
        return snapshot.directory if snapshot is not None else None

    async def retrieve_browser_session_snapshot(
        self, organization_id: str, workflow_permanent_id: str, *, allow_sealed_fallback: bool = False
    ) -> BrowserProfileSnapshot | None:
        return await retrieve_remote_profile(
            self._workflow_session_uris(organization_id, workflow_permanent_id),
            organization_id,
            workflow_permanent_id,
            download=self._download_profile_archive,
            stat=self._profile_object_info,
            purpose=WORKFLOW_SESSION_ENCRYPTION_PURPOSE,
            allow_sealed_fallback=allow_sealed_fallback,
        )

    async def delete_browser_session(self, organization_id: str, workflow_permanent_id: str) -> None:
        for uri in self._workflow_session_uris(organization_id, workflow_permanent_id):
            await self.async_client.delete_file(uri, log_exception=True, raise_on_error=True)

    @staticmethod
    def _profile_uris(organization_id: str, profile_id: str) -> tuple[str, str]:
        base = f"s3://{settings.AWS_S3_BUCKET_BROWSER_SESSIONS}/{settings.ENV}"
        return profile_archive_uris(base, organization_id, profile_id)

    async def _download_profile_archive(
        self, uri: str, *, log_exception: bool, raise_on_error: bool = False, on_version: Callable[[str], None]
    ) -> bytes | None:
        return await self.async_client.download_file(
            uri, log_exception=log_exception, raise_on_error=raise_on_error, on_version=on_version
        )

    async def _profile_object_info(self, uri: str) -> dict | None:
        return await s3_object_info_if_exists(self.async_client, uri)

    async def store_browser_profile(
        self,
        organization_id: str,
        profile_id: str,
        directory: str,
        *,
        require_encryption: bool = False,
        confirm_creation: bool = False,
        strict_traversal: bool = False,
        source_browser_type: str | None = None,
    ) -> None:
        """Store browser profile to S3."""
        sc = await self._get_storage_class_for_org(organization_id, settings.AWS_S3_BUCKET_BROWSER_SESSIONS)

        async def upload_profile(profile_uri: str, zip_file_path: str) -> None:
            LOG.debug(
                "Storing browser profile",
                organization_id=organization_id,
                profile_id=profile_id,
                zip_file_path=zip_file_path,
                profile_uri=profile_uri,
                storage_class=sc,
            )
            await self.async_client.upload_file_from_path(
                profile_uri, zip_file_path, storage_class=sc, raise_exception=True
            )

        await store_remote_profile(
            self._profile_uris(organization_id, profile_id),
            organization_id,
            profile_id,
            directory,
            stat=self._profile_object_info,
            upload=upload_profile,
            delete=partial(self.async_client.delete_file, raise_on_error=True),
            require_encryption=require_encryption,
            confirm_creation=confirm_creation,
            strict_traversal=strict_traversal,
            **profile_writer_options(source_browser_type),
        )

    async def retrieve_browser_profile(self, organization_id: str, profile_id: str) -> str | None:
        """Retrieve browser profile from S3."""
        snapshot = await self.retrieve_browser_profile_snapshot(organization_id, profile_id)
        return snapshot.directory if snapshot is not None else None

    async def retrieve_browser_profile_snapshot(
        self, organization_id: str, profile_id: str, *, copy: bool = False
    ) -> BrowserProfileSnapshot | None:
        return await retrieve_remote_profile(
            self._profile_uris(organization_id, profile_id),
            organization_id,
            profile_id,
            download=self._download_profile_archive,
            stat=self._profile_object_info,
        )

    async def _saved_profile_info(self, organization_id: str, profile_id: str) -> dict | None:
        uri, sealed_uri = self._profile_uris(organization_id, profile_id)
        saved, _ = await find_profile_object(uri, sealed_uri, self._profile_object_info)
        return saved

    async def browser_profile_exists(self, organization_id: str, profile_id: str) -> bool:
        """Cheap existence check (head_object) — avoids downloading the archive just to know it exists."""
        return await self._saved_profile_info(organization_id, profile_id) is not None

    async def get_browser_profile_etag(
        self, organization_id: str, profile_id: str, *, encrypted: bool | None = None
    ) -> str | None:
        info = await self._saved_profile_info(organization_id, profile_id)
        etag = info.get("ETag") if info else None
        return str(etag) if etag else None

    async def delete_browser_profile(self, organization_id: str, profile_id: str, hard_delete: bool = False) -> None:
        """Delete a browser profile from S3. The bucket is Suspended (no versioning), so a plain
        DeleteObject genuinely erases each profile archive. hard_delete=True RAISES on an S3
        failure so the caller can't falsely report a cookie-bearing archive erased (the reap then leaves
        the profile row for retry/discovery instead of a silent orphan); soft delete is best-effort — a
        reap failure must not break the promote or the soft-delete that triggered it."""
        profile_uri, sealed_uri = self._profile_uris(organization_id, profile_id)
        LOG.info(
            "Deleting browser profile",
            organization_id=organization_id,
            profile_id=profile_id,
            profile_uri=profile_uri,
            hard_delete=hard_delete,
        )
        # DeleteObject is idempotent: deleting a missing key is a no-op. A hard delete propagates a real
        # failure (raise_on_error) so the erasure is never silently reported complete; soft delete swallows.
        # Erase legacy first so a failed deletion cannot expose stale plaintext as the current profile.
        try:
            for uri in (profile_uri, sealed_uri):
                await self.async_client.delete_file(uri, raise_on_error=True)
        except Exception:
            if hard_delete:
                raise

    async def list_downloaded_files_in_browser_session(
        self, organization_id: str, browser_session_id: str
    ) -> list[str]:
        """Return S3 URIs of completed downloads in the session.

        DB-backed: artifact rows are the source of truth when the keyring is set.
        Used by the agent for baseline-before / baseline-after diffs to detect
        newly-downloaded files. Excludes ``*.crdownload`` partials; those go
        through ``list_downloading_files_in_browser_session`` instead.

        Lists S3 instead when the keyring is unset (OSS default, where the rows
        are not consulted) or when the DB lookup itself raises.
        """
        return await self._list_downloads_for_session(
            organization_id=organization_id,
            browser_session_id=browser_session_id,
            in_progress=False,
        )

    async def _list_downloads_for_session(
        self,
        *,
        organization_id: str,
        browser_session_id: str,
        in_progress: bool,
    ) -> list[str]:
        """Shared DB-backed lister with a partial-vs-final discriminator.

        Centralizes the keyring-gating + DB-failure-fallback so the two public
        methods stay parallel.
        """
        if settings.ARTIFACT_CONTENT_HMAC_KEYRING:
            try:
                artifacts = await app.DATABASE.artifacts.list_artifacts_for_browser_session_by_type(
                    browser_session_id=browser_session_id,
                    organization_id=organization_id,
                    artifact_type=ArtifactType.DOWNLOAD,
                )
            except Exception:
                LOG.warning(
                    "Failed to list browser-session download artifacts; falling back to S3 LIST",
                    organization_id=organization_id,
                    browser_session_id=browser_session_id,
                    in_progress=in_progress,
                    exc_info=True,
                )
                artifacts = None
            if artifacts is not None:
                # Honour the partial-vs-final discriminator the agent expects.
                return [a.uri for a in artifacts if a.uri and a.uri.endswith(BROWSER_DOWNLOADING_SUFFIX) == in_progress]

        return list(
            await self._list_session_download_objects(organization_id, browser_session_id, in_progress=in_progress)
        )

    async def get_shared_downloaded_files_in_browser_session(
        self,
        organization_id: str,
        browser_session_id: str,
        *,
        artifact_lookup: BrowserSessionArtifactLookup | None = None,
    ) -> list[FileInfo]:
        # With the keyring set, artifact rows are the source of truth: a lookup that succeeds and finds nothing
        # means no downloads, so S3 is not listed. Without a keyring (OSS default) this lists S3 and presigns, so
        # webhook consumers with no API key can still fetch the files.
        if settings.ARTIFACT_CONTENT_HMAC_KEYRING:
            try:
                lookup: BrowserSessionArtifactLookup = (
                    artifact_lookup or app.DATABASE.artifacts.list_artifacts_for_browser_session_by_type
                )
                artifacts = await lookup(
                    browser_session_id=browser_session_id,
                    organization_id=organization_id,
                    artifact_type=ArtifactType.DOWNLOAD,
                )
            except Exception:
                LOG.warning(
                    "Failed to look up browser-session download artifacts; falling back to S3 listing",
                    organization_id=organization_id,
                    browser_session_id=browser_session_id,
                    exc_info=True,
                )
            else:
                # Filter out in-progress partials — the user-facing listing must
                # only show completed downloads. Partials still live as artifact
                # rows so the agent can detect "still downloading" via DB query.
                artifacts = [a for a in artifacts if a.uri and not a.uri.endswith(BROWSER_DOWNLOADING_SUFFIX)]
                return await _file_infos_from_download_artifacts(artifacts)

        return await self._get_shared_downloaded_files_in_browser_session_via_listing(
            organization_id=organization_id, browser_session_id=browser_session_id
        )

    async def _safe_get_object_info(self, uri: str, *, distinguish_missing: bool = False) -> dict | None:
        try:
            return await self.async_client.get_object_info(uri)
        except Exception as error:
            if distinguish_missing and self.async_client._error_code(error) in {"404", "NoSuchKey", "NotFound"}:
                return {}
            LOG.warning("Object info retrieval failed", uri=uri, exc_info=True)
            return None

    async def _bounded_get_object_infos(
        self, keys: list[str], *, distinguish_missing: bool = False
    ) -> list[dict | None]:
        """Fan out head_object across keys under the instance-wide cap.

        Uses ``self._head_object_semaphore`` so concurrent callers on the same
        ``S3Storage`` (e.g. the per-session fanout inside
        ``/browser_sessions/history``) share one limit instead of each getting
        its own — otherwise page_size x cap could blow past S3 client limits.
        """
        if not keys:
            return []

        async def _bounded(uri: str) -> dict | None:
            async with self._head_object_semaphore:
                if distinguish_missing:
                    return await self._safe_get_object_info(uri, distinguish_missing=True)
                return await self._safe_get_object_info(uri)

        return await asyncio.gather(*[_bounded(key) for key in keys])

    async def _resilient_presign(
        self, keys: list[str], attachment_filenames: list[str | None] | None = None
    ) -> list[str | None]:
        """Batch presign with per-key fallback so one failure does not drop every URL."""
        if not keys:
            return []
        batched = await self.async_client.create_presigned_urls(keys, attachment_filenames=attachment_filenames)
        if batched is not None and len(batched) == len(keys):
            return list(batched)

        LOG.warning(
            "Batch presign failed or returned wrong length; falling back to per-key signing",
            requested=len(keys),
            returned=(len(batched) if batched is not None else None),
        )

        async def _sign_one(uri: str, attachment_filename: str | None) -> str | None:
            try:
                signed = await self.async_client.create_presigned_urls(
                    [uri], attachment_filenames=None if attachment_filenames is None else [attachment_filename]
                )
                return signed[0] if signed else None
            except Exception:
                LOG.exception("Per-key presign failed", uri=uri)
                return None

        names = attachment_filenames or [None] * len(keys)
        return await asyncio.gather(*[_sign_one(key, name) for key, name in zip(keys, names)])

    async def _get_shared_downloaded_files_in_browser_session_via_listing(
        self, *, organization_id: str, browser_session_id: str
    ) -> list[FileInfo]:
        # Direct S3 LIST, only for OSS deployments without a keyring and for a
        # failed row lookup. ``list_downloaded_files_in_browser_session`` returns
        # S3 URIs, not presigned FileInfos, so it is not reused here.
        objects = await self._list_session_download_objects(organization_id, browser_session_id, in_progress=False)
        file_infos: list[FileInfo] = []
        if settings.SKYVERN_STORAGE_TYPE == "s3cloud":
            registered = [row for row in objects.values() if row is not None]
            file_infos = await _file_infos_from_download_artifacts(registered)
            objects = {uri: row for uri, row in objects.items() if row is None}
        object_keys = list(objects)
        if not object_keys:
            return file_infos

        object_infos = await self._bounded_get_object_infos(object_keys)
        filenames = [
            getattr(objects[key], "download_filename", None)
            or ((object_info or {}).get("Metadata") or {}).get("original_filename", os.path.basename(key))
            for key, object_info in zip(object_keys, object_infos)
        ]
        urls = await self._session_listing_urls(
            organization_id, browser_session_id, ArtifactType.DOWNLOAD, object_keys, filenames
        )

        for object_info, filename, url in zip(object_infos, filenames, urls):
            if url is None:
                continue
            metadata = (object_info or {}).get("Metadata") or {}
            modified_at: datetime | None = (object_info or {}).get("LastModified")
            content_length: int | None = (object_info or {}).get("ContentLength")
            checksum = metadata.get("sha256_checksum") if metadata else None

            file_infos.append(
                FileInfo(
                    url=url,
                    checksum=checksum,
                    filename=filename,
                    file_size=content_length,
                    modified_at=modified_at,
                )
            )

        return file_infos

    async def _listed_artifact_url_expiry(self, organization_id: str) -> int:
        try:
            return await app.ARTIFACT_MANAGER.resolve_artifact_url_expiry_seconds(organization_id)
        except Exception as error:
            LOG.warning("Using minimum artifact fallback URL expiry", error_type=type(error).__name__)
            return ARTIFACT_URL_EXPIRY_SECONDS_MIN

    async def _session_listing_urls(
        self,
        organization_id: str,
        browser_session_id: str,
        artifact_type: ArtifactType,
        object_uris: list[str],
        filenames: list[str],
    ) -> list[str | None]:
        signing_keyring = settings.ARTIFACT_CONTENT_HMAC_KEYRING
        if settings.SKYVERN_STORAGE_TYPE != "s3cloud":
            return await self._resilient_presign(
                object_uris, attachment_filenames=list(filenames) if artifact_type == ArtifactType.DOWNLOAD else None
            )
        if not signing_keyring:
            return [None] * len(object_uris)

        keyring = parse_keyring(signing_keyring)
        expiry_seconds = await self._listed_artifact_url_expiry(organization_id)
        expiry_seconds = artifact_url_expiry_seconds_for_type(artifact_type, expiry_seconds) or expiry_seconds
        urls: list[str | None] = []
        for object_uri, filename in zip(object_uris, filenames, strict=True):
            uri = S3Uri(object_uri)
            fallback = scoped_s3_artifact_fallback(
                bucket=uri.bucket,
                key=uri.key,
                filename=filename,
                uploads_bucket=settings.AWS_S3_BUCKET_UPLOADS,
                artifacts_bucket=settings.AWS_S3_BUCKET_ARTIFACTS,
                environment=settings.ENV,
            )
            if (
                fallback is None
                or fallback.organization_id != organization_id
                or fallback.browser_session_id != browser_session_id
                or fallback.artifact_type != artifact_type
            ):
                urls.append(None)
                continue
            urls.append(
                sign_s3_artifact_fallback_url(
                    settings.SKYVERN_BASE_URL,
                    fallback=fallback,
                    keyring=keyring,
                    expiry_seconds=expiry_seconds,
                )
            )
        return urls

    async def _list_session_download_objects(
        self, organization_id: str, browser_session_id: str, *, in_progress: bool
    ) -> dict[str, Artifact | None]:
        bucket = settings.AWS_S3_BUCKET_ARTIFACTS
        base = (
            f"s3://{bucket}/{self._PATH_VERSION}/{settings.ENV}/{organization_id}/browser_sessions/{browser_session_id}"
        )
        prefix = f"{S3Uri(base).key}/downloads/"
        keys = [
            f"s3://{bucket}/{key}"
            for key in await self.async_client.list_files(uri=f"{base}/downloads")
            if key.startswith(prefix) and key.endswith(BROWSER_DOWNLOADING_SUFFIX) == in_progress
        ]
        cell_keys = {key for key in keys if is_browser_cell_download_uri(key)}
        registered = {}
        if cell_keys:
            try:
                rows = await app.DATABASE.artifacts.list_artifacts_for_browser_session_by_type(
                    browser_session_id, organization_id, ArtifactType.DOWNLOAD
                )
                registered = {row.uri: row for row in rows}
            except Exception:
                LOG.warning(
                    "Browser cell download registration unavailable",
                    browser_session_id=browser_session_id,
                    exc_info=True,
                )
        legacy_session = False
        if cell_keys.difference(registered):
            # The controller also uploads nested paths with no date directory. Only a positively
            # identified ordinary session can expose a key whose Cell registration is unproven.
            try:
                async with asyncio.timeout(2):
                    session = await app.DATABASE.browser_sessions.get_persistent_browser_session(
                        browser_session_id, organization_id
                    )
                legacy_session = (
                    session is not None
                    and session.browser_vendor != "skyvern_sandbox"
                    and (session.browser_vendor is not None or session.started_at is not None)
                )
            except Exception:
                LOG.warning(
                    "Browser session download provider could not be confirmed", browser_session_id=browser_session_id
                )
        return {key: registered.get(key) for key in keys if legacy_session or key in registered or key not in cell_keys}

    async def list_downloading_files_in_browser_session(
        self, organization_id: str, browser_session_id: str
    ) -> list[str]:
        """Return S3 URIs of in-progress downloads (``*.crdownload``).

        DB-backed (artifact rows are the source of truth). The watcher creates
        a partial artifact row (``checksum=None``) the moment Chrome opens the
        ``.crdownload`` file; that row is dropped when Chrome's atomic rename
        fires ``Change.deleted``. Used by ``complete_on_download`` task blocks
        to wait until in-flight downloads finish.
        """
        return await self._list_downloads_for_session(
            organization_id=organization_id,
            browser_session_id=browser_session_id,
            in_progress=True,
        )

    async def get_shared_recordings_in_browser_session(
        self,
        organization_id: str,
        browser_session_id: str,
        *,
        artifact_lookup: BrowserSessionArtifactLookup | None = None,
    ) -> list[FileInfo]:
        """Get recording files for a browser session.

        When the keyring is configured, RECORDING rows scoped to the session are
        the source of truth: build short signed ``/v1/artifacts/{id}/content``
        URLs from them, and return nothing when there are none. Listing S3
        covers lookup failures and self-hosted deployments without signing.
        """
        if settings.ARTIFACT_CONTENT_HMAC_KEYRING:
            try:
                lookup: BrowserSessionArtifactLookup = (
                    artifact_lookup or app.DATABASE.artifacts.list_artifacts_for_browser_session_by_type
                )
                artifacts = await lookup(
                    browser_session_id=browser_session_id,
                    organization_id=organization_id,
                    artifact_type=ArtifactType.RECORDING,
                )
            except Exception:
                LOG.warning(
                    "Failed to look up browser-session recording artifacts; falling back to S3 listing",
                    organization_id=organization_id,
                    browser_session_id=browser_session_id,
                    exc_info=True,
                )
            else:
                # Defensive extension filter — same as the listing path —
                # in case a non-recording row sneaks under the same browser_session_id.
                artifacts = [
                    a
                    for a in artifacts
                    if a.uri and (a.uri.lower().endswith(".webm") or a.uri.lower().endswith(".mp4"))
                ]
                file_infos = await _file_infos_from_artifacts(artifacts, artifact_type=ArtifactType.RECORDING)
                # Newest first — match the listing path's ordering.
                file_infos.sort(key=lambda f: (f.modified_at is not None, f.modified_at), reverse=True)
                return file_infos

        return await self._get_shared_recordings_in_browser_session_via_listing(
            organization_id=organization_id, browser_session_id=browser_session_id
        )

    async def _get_shared_recordings_in_browser_session_via_listing(
        self, *, organization_id: str, browser_session_id: str
    ) -> list[FileInfo]:
        # Direct S3 LIST, only for OSS deployments without a keyring and for a
        # failed row lookup. Every call is a billable ListObjects request.
        bucket = settings.AWS_S3_BUCKET_ARTIFACTS
        listing_uri = f"s3://{bucket}/{self._PATH_VERSION}/{settings.ENV}/{organization_id}/browser_sessions/{browser_session_id}/videos"
        prefix = f"{S3Uri(listing_uri).key}/"
        all_keys = [
            f"s3://{bucket}/{file}"
            for file in await self.async_client.list_files(uri=listing_uri)
            if file.startswith(prefix)
        ]
        if len(all_keys) == 0:
            return []

        # Playwright's record_video_dir should only contain .webm files; filter defensively.
        candidate_keys: list[str] = []
        for key in all_keys:
            key_lower = key.lower()
            if key_lower.endswith(".webm") or key_lower.endswith(".mp4"):
                candidate_keys.append(key)
            else:
                LOG.warning(
                    "Skipping recording file with unsupported extension",
                    uri=key,
                    organization_id=organization_id,
                    browser_session_id=browser_session_id,
                )
        if not candidate_keys:
            return []

        # Defer presign until zero-byte uploads are filtered out so we never sign discards.
        candidate_infos = await self._bounded_get_object_infos(candidate_keys)
        kept: list[tuple[str, dict | None]] = []
        for key, info in zip(candidate_keys, candidate_infos):
            if info is not None and info.get("ContentLength") == 0:
                continue
            kept.append((key, info))
        if not kept:
            return []

        object_keys = [key for key, _ in kept]
        object_infos = [info for _, info in kept]
        filenames = [
            ((info or {}).get("Metadata") or {}).get("original_filename", os.path.basename(key)) for key, info in kept
        ]
        urls = await self._session_listing_urls(
            organization_id, browser_session_id, ArtifactType.RECORDING, object_keys, filenames
        )

        file_infos: list[FileInfo] = []
        for object_info, filename, url in zip(object_infos, filenames, urls):
            if url is None:
                continue
            metadata = (object_info or {}).get("Metadata") or {}
            modified_at: datetime | None = (object_info or {}).get("LastModified")
            content_length: int | None = (object_info or {}).get("ContentLength")

            checksum = metadata.get("sha256_checksum") if metadata else None

            file_infos.append(
                FileInfo(
                    url=url,
                    checksum=checksum,
                    filename=filename,
                    file_size=content_length,
                    modified_at=modified_at,
                )
            )

        # Prefer the newest recording first (S3 list order is not guaranteed).
        # Treat None as "oldest".
        file_infos.sort(key=lambda f: (f.modified_at is not None, f.modified_at), reverse=True)
        return file_infos

    async def save_downloaded_files(
        self,
        organization_id: str,
        run_id: str | None,
        *,
        attempt_number: int | None = None,
        files: Mapping[str, str] | None = None,
    ) -> None:
        sc = await self._get_storage_class_for_org(organization_id, settings.AWS_S3_BUCKET_UPLOADS)
        base_uri = (
            f"s3://{settings.AWS_S3_BUCKET_UPLOADS}/{DOWNLOAD_FILE_PREFIX}/{settings.ENV}/{organization_id}/{run_id}"
        )

        await self._save_downloaded_files_from_local(
            organization_id=organization_id,
            run_id=run_id,
            base_uri=base_uri,
            storage_class=sc,
            attempt_number=attempt_number,
            files=files,
        )

    async def _save_downloaded_files_from_local(
        self,
        organization_id: str,
        run_id: str | None,
        base_uri: str,
        storage_class: S3StorageClass,
        attempt_number: int | None = None,
        files: Mapping[str, str] | None = None,
    ) -> None:
        """Save files from local download directory to S3."""
        download_dir = get_download_dir(run_id=run_id)
        if files is None and not os.listdir(download_dir):
            return
        retry_workflow_run_id, attempt_number, retry_attempt_started_at = await resolve_download_attempt_fail_open(
            organization_id, run_id, attempt_number=attempt_number
        )
        retry_attempt = run_id is not None and attempt_number > 1
        if retry_attempt:
            base_uri = f"{base_uri}/attempts/{attempt_number}"
        already_saved = (
            download_checksums_by_uri(
                (await self._list_download_artifacts_safe(organization_id=organization_id, run_id=run_id))[0]
            )
            if run_id is not None
            else {}
        )
        skipped_files: list[str] = []
        unchanged_file_count = 0
        entries = await downloads_to_save(download_dir, files, retry_attempt_started_at if retry_attempt else None)
        extend_download_save_timeout([(f"{base_uri}/{key}", fpath) for key, fpath in entries], already_saved)
        for key, fpath in entries:
            file = os.path.basename(key)
            uri = f"{base_uri}/{key}"
            checksum = await calculate_sha256_in_thread(fpath)
            # Cleanup runs repeatedly over a growing download dir; re-sending bytes that are
            # already in the uploads bucket is what outgrows SAVE_DOWNLOADED_FILES_TIMEOUT.
            if already_saved.get(uri) == checksum:
                unchanged_file_count += 1
                if run_id is not None:
                    await app.ARTIFACT_MANAGER.record_unchanged_download(
                        organization_id=organization_id, run_id=run_id, uri=uri, checksum=checksum, source_path=fpath
                    )
                continue
            file_size = _safe_get_file_size(fpath)
            # S3 object metadata only allows ASCII; non-ASCII filenames (CJK,
            # emoji) would otherwise raise ParamValidationError at upload time.
            # The full filename is still preserved in the S3 key and on the
            # Artifact row's URI.
            metadata: dict[str, str] = {"sha256_checksum": checksum}
            if file.isascii():
                metadata["original_filename"] = file
            # Upload with raise_exception=True so a partial failure aborts
            # this iteration and we never create an Artifact row for bytes
            # that didn't actually land in S3.
            try:
                await self.async_client.upload_file_from_path(
                    uri=uri,
                    file_path=fpath,
                    metadata=metadata,
                    storage_class=storage_class,
                    raise_exception=True,
                )
            except Exception:
                LOG.warning(
                    "Skipping downloaded file — S3 upload failed",
                    file=file,
                    organization_id=organization_id,
                    run_id=run_id,
                    exc_info=True,
                )
                skipped_files.append(file)
                continue

            # Register the file as an Artifact so GET run output can serve it via
            # the signed /v1/artifacts/{id}/content endpoint (SKY-8861). Persist
            # the SHA-256 we already computed so retrieval doesn't need an
            # extra S3 HEAD per file.
            if run_id is not None:
                try:
                    await app.ARTIFACT_MANAGER.create_download_artifact(
                        organization_id=organization_id,
                        run_id=run_id,
                        uri=uri,
                        filename=file,
                        workflow_run_id=retry_workflow_run_id if retry_attempt else None,
                        checksum=checksum,
                        file_size=file_size,
                        source_path=fpath,
                    )
                except Exception:
                    LOG.warning(
                        "Failed to register downloaded file as artifact",
                        file=file,
                        organization_id=organization_id,
                        run_id=run_id,
                        exc_info=True,
                    )
                    skipped_files.append(file)
        if unchanged_file_count:
            LOG.info(
                "Skipped downloaded files already saved with the same checksum",
                organization_id=organization_id,
                run_id=run_id,
                unchanged_file_count=unchanged_file_count,
                total_file_count=len(entries),
            )
        if skipped_files:
            raise DownloadSaveIncompleteError(skipped_files)

    async def get_downloaded_files(
        self, organization_id: str, run_id: str | None, attempt_started_at: datetime | None = None
    ) -> list[FileInfo]:
        # With the keyring set, the run's DOWNLOAD rows are the source of truth: each row carries the SHA-256 and
        # what a signed /v1/artifacts/{id}/content URL needs, so there is no S3 LIST or per-file HEAD, and a run with
        # no rows has no downloads. Without a keyring (OSS default) the signed endpoint needs an API key that webhook
        # consumers lack, so this lists S3 when the keyring is unset or the row lookup fails.

        # ``download_row_count`` stays None when the rows were never queried (no keyring, no run id,
        # or the lookup failed), so an unqueried read is never reported as a read that found nothing.
        download_row_count: int | None = None
        rows_lookup_failed = False
        download_artifacts: list[Artifact] | None = None
        if run_id is not None and settings.ARTIFACT_CONTENT_HMAC_KEYRING:
            download_artifacts, rows_lookup_failed = await self._list_download_artifacts_safe(
                organization_id=organization_id, run_id=run_id
            )
            if not rows_lookup_failed:
                download_row_count = len(download_artifacts)
                download_artifacts = dedupe_run_scoped_download_artifacts(
                    download_artifacts, attempt_started_at=attempt_started_at
                )
                file_infos = await _file_infos_from_download_artifacts(download_artifacts)
                if not file_infos:
                    self._log_empty_downloads_read(
                        organization_id=organization_id,
                        run_id=run_id,
                        download_row_count=download_row_count,
                        rows_lookup_failed=False,
                        skip_fired=not download_artifacts,
                        rows_present_but_unresolvable=bool(download_artifacts),
                        listed=False,
                    )
                elif _uses_api_run_download_fallback():
                    self._set_run_download_object_signatures(file_infos, download_artifacts, organization_id, run_id)
                return file_infos

        file_infos = await self._get_downloaded_files_via_s3_listing(
            organization_id=organization_id,
            run_id=run_id,
            download_artifacts=download_artifacts,
        )
        if not file_infos:
            self._log_empty_downloads_read(
                organization_id=organization_id,
                run_id=run_id,
                download_row_count=download_row_count,
                rows_lookup_failed=rows_lookup_failed,
                skip_fired=False,
                rows_present_but_unresolvable=False,
                listed=True,
            )
        return file_infos

    @staticmethod
    def _set_run_download_object_signatures(
        file_infos: list[FileInfo], artifacts: list[Artifact], organization_id: str, run_id: str
    ) -> None:
        bucket = settings.AWS_S3_BUCKET_UPLOADS
        bucket_uri = f"s3://{bucket}/"
        run_prefix = f"{bucket_uri}{DOWNLOAD_FILE_PREFIX}/{settings.ENV}/{organization_id}/{run_id}/"
        uris_by_id = {
            artifact.artifact_id: artifact.uri
            for artifact in artifacts
            if not artifact.bundle_key and artifact.uri.startswith(run_prefix)
        }
        for file_info in file_infos:
            uri = uris_by_id.get(file_info.artifact_id or "")
            if uri is not None and scoped_s3_artifact_fallback(
                bucket=bucket,
                key=uri.removeprefix(bucket_uri),
                filename=file_info.filename or "",
                uploads_bucket=bucket,
                artifacts_bucket=settings.AWS_S3_BUCKET_ARTIFACTS,
                environment=settings.ENV,
            ):
                file_info._s3_object_signature = _s3_download_object_signature(uri)

    def _log_empty_downloads_read(
        self,
        *,
        organization_id: str,
        run_id: str | None,
        download_row_count: int | None,
        rows_lookup_failed: bool,
        skip_fired: bool,
        rows_present_but_unresolvable: bool,
        listed: bool,
    ) -> None:
        decision = empty_read_decision(
            download_row_count=download_row_count,
            rows_lookup_failed=rows_lookup_failed,
            skip_fired=skip_fired,
            rows_present_but_unresolvable=rows_present_but_unresolvable,
            listed=listed,
        )
        dump_download_visibility_inputs("empty_read", {"run_id": run_id, **decision})
        LOG.debug(
            "downloads.empty_read",
            organization_id=organization_id,
            run_id=run_id,
            **decision,
        )

    async def _list_download_artifacts_safe(self, *, organization_id: str, run_id: str) -> tuple[list[Artifact], bool]:
        """The run's DOWNLOAD rows, plus whether the lookup itself failed.

        The failure flag is what separates "this run has no download rows" from "we could not tell".
        """
        try:
            artifacts = await app.DATABASE.artifacts.list_artifacts_for_run_by_type(
                run_id=run_id,
                organization_id=organization_id,
                artifact_type=ArtifactType.DOWNLOAD,
            )
        except Exception:
            LOG.warning(
                "Failed to look up download artifacts; falling back to S3 listing",
                organization_id=organization_id,
                run_id=run_id,
                exc_info=True,
            )
            return [], True
        return artifacts, False

    async def _get_downloaded_files_via_s3_listing(
        self,
        *,
        organization_id: str,
        run_id: str | None,
        download_artifacts: list[Artifact] | None = None,
    ) -> list[FileInfo]:
        standalone = settings.INFRA_PROVIDER == "standalone"
        api_fallback = _uses_api_run_download_fallback()
        signing_keyring = settings.ARTIFACT_CONTENT_HMAC_KEYRING
        if (standalone and run_id is None) or (api_fallback and not signing_keyring):
            LOG.warning("Cloud download fallback unavailable without a scoped signing path")
            return []
        keyring = parse_keyring(signing_keyring) if api_fallback and signing_keyring else None
        if download_artifacts is None and run_id is not None:
            download_artifacts, _ = await self._list_download_artifacts_safe(
                organization_id=organization_id,
                run_id=run_id,
            )
        artifacts_by_uri = {artifact.uri: artifact for artifact in download_artifacts or []}
        bucket = settings.AWS_S3_BUCKET_UPLOADS
        key_prefix = f"{DOWNLOAD_FILE_PREFIX}/{settings.ENV}/{organization_id}/{run_id}"
        uri = f"s3://{bucket}/{key_prefix}"
        object_keys = await self.async_client.list_files(uri=f"{uri}/" if keyring is not None else uri)
        if standalone and not object_keys:
            return []

        expiry_seconds = (
            await self._listed_artifact_url_expiry(organization_id)
            if keyring is not None
            else ARTIFACT_URL_EXPIRY_SECONDS_MIN
        )

        file_infos: list[FileInfo] = []
        # Standalone serves registered rows through signed artifact URLs; its fallback only serves the run prefix.
        for cell_artifact in download_artifacts or []:
            if (
                standalone
                or cell_artifact.browser_session_id is None
                or not is_browser_cell_download_artifact(cell_artifact.artifact_id, cell_artifact.uri)
            ):
                continue
            self.assert_managed_file_access(cell_artifact.uri, organization_id)
            display_name = cell_artifact.download_filename or os.path.basename(cell_artifact.uri)
            if keyring is not None:
                url = await app.ARTIFACT_MANAGER.resolve_share_url(cell_artifact, expiry_seconds=expiry_seconds)
            else:
                urls = await self.async_client.create_presigned_urls(
                    [cell_artifact.uri], attachment_filenames=[display_name]
                )
                url = urls[0] if urls else None
            if url:
                file_infos.append(
                    FileInfo(
                        url=url,
                        filename=display_name,
                        checksum=cell_artifact.checksum,
                        file_size=cell_artifact.file_size,
                        modified_at=cell_artifact.modified_at,
                        artifact_id=cell_artifact.artifact_id,
                    )
                )
        for key in object_keys:
            if key.endswith(BROWSER_DOWNLOADING_SUFFIX):
                continue
            if keyring is not None and not key.startswith(f"{key_prefix}/"):
                continue
            object_uri = f"s3://{bucket}/{key}"

            metadata = {}
            content_length: int | None = None
            blob_modified_at = None
            try:
                object_info = await self.async_client.get_object_info(object_uri)
                metadata = object_info.get("Metadata", {})
                content_length = object_info.get("ContentLength")
                blob_modified_at = object_info.get("LastModified")
            except Exception:
                LOG.warning("Object info retrieval failed", uri=object_uri, exc_info=True)
            filename = os.path.basename(key)
            checksum = metadata.get("sha256_checksum") if metadata else None
            display_name = metadata.get("original_filename", filename) if metadata else filename
            artifact = artifacts_by_uri.get(object_uri)

            if keyring is not None:
                fallback = scoped_s3_artifact_fallback(
                    bucket=bucket,
                    key=key,
                    filename=display_name,
                    uploads_bucket=bucket,
                    artifacts_bucket=settings.AWS_S3_BUCKET_ARTIFACTS,
                    environment=settings.ENV,
                )
                if fallback is None:
                    continue
                url = sign_s3_artifact_fallback_url(
                    settings.SKYVERN_BASE_URL,
                    fallback=fallback,
                    keyring=keyring,
                    expiry_seconds=expiry_seconds,
                )
            else:
                presigned_urls = await self.async_client.create_presigned_urls(
                    [object_uri], attachment_filenames=[display_name]
                )
                if not presigned_urls:
                    continue
                url = presigned_urls[0]

            file_info = FileInfo(
                url=url,
                checksum=checksum,
                filename=display_name,
                file_size=content_length,
                modified_at=artifact.modified_at if artifact is not None else blob_modified_at,
                artifact_id=artifact.artifact_id if artifact is not None else None,
            )
            if keyring is not None and (artifact is None or not artifact.bundle_key):
                file_info._s3_object_signature = _s3_download_object_signature(object_uri)
            file_infos.append(file_info)
        return file_infos

    async def save_legacy_file(
        self, *, organization_id: str, filename: str, fileObj: BinaryIO
    ) -> tuple[str, str] | None:
        todays_date = datetime.now(tz=timezone.utc).strftime("%Y-%m-%d")
        bucket = settings.AWS_S3_BUCKET_UPLOADS
        sc = await self._get_storage_class_for_org(organization_id, bucket)
        # First try uploading with original filename
        try:
            sanitized_filename = os.path.basename(filename)  # Remove any path components
            s3_uri = f"s3://{bucket}/{settings.ENV}/{organization_id}/{todays_date}/{sanitized_filename}"
            uploaded_s3_uri = await self.async_client.upload_file_stream(s3_uri, fileObj, storage_class=sc)
        except Exception:
            LOG.error("Failed to upload file to S3", exc_info=True)
            uploaded_s3_uri = None

        # If upload fails, try again with UUID prefix
        if not uploaded_s3_uri:
            uuid_prefixed_filename = f"{str(uuid.uuid4())}_{filename}"
            s3_uri = f"s3://{bucket}/{settings.ENV}/{organization_id}/{todays_date}/{uuid_prefixed_filename}"
            fileObj.seek(0)  # Reset file pointer
            uploaded_s3_uri = await self.async_client.upload_file_stream(s3_uri, fileObj, storage_class=sc)

        if not uploaded_s3_uri:
            LOG.error(
                "Failed to upload file to S3 after retrying with UUID prefix",
                organization_id=organization_id,
                storage_class=sc,
                filename=filename,
                exc_info=True,
            )
            return None
        LOG.debug(
            "Legacy file upload",
            organization_id=organization_id,
            storage_class=sc,
            filename=filename,
            uploaded_s3_uri=uploaded_s3_uri,
        )
        # Generate a presigned URL for the uploaded file
        presigned_urls = await self.async_client.create_presigned_urls([uploaded_s3_uri], attachment_filenames=[None])
        if not presigned_urls:
            LOG.error(
                "Failed to create presigned URL for uploaded file",
                organization_id=organization_id,
                storage_class=sc,
                uploaded_s3_uri=uploaded_s3_uri,
                filename=filename,
                exc_info=True,
            )
            return None
        return presigned_urls[0], uploaded_s3_uri

    async def delete_legacy_file(self, *, organization_id: str, uri: str) -> None:
        self.assert_managed_file_access(uri, organization_id)
        await self.async_client.delete_file(uri, log_exception=True, raise_on_error=True)

    def _build_browser_session_uri(
        self,
        organization_id: str,
        browser_session_id: str,
        artifact_type: str,
        remote_path: str,
        date: str | None = None,
    ) -> str:
        """Build the S3 URI for a browser session file."""
        base = f"s3://{self.bucket}/{self._PATH_VERSION}/{settings.ENV}/{organization_id}/browser_sessions/{browser_session_id}/{artifact_type}"
        if date:
            return f"{base}/{date}/{remote_path}"
        return f"{base}/{remote_path}"

    async def store_observed_session_download(
        self,
        *,
        organization_id: str,
        browser_session_id: str,
        download_id: uuid.UUID,
        filename: str,
        data: bytes | DownloadParts,
        run_id: str | None,
        observed_at: datetime,
        register: Callable[..., Awaitable[None]] | None = None,
    ) -> str:
        if not filename or filename in {".", ".."} or "/" in filename or "\\" in filename:
            raise ValueError("session download requires a filename")
        uri = self._build_browser_session_uri(
            organization_id,
            browser_session_id,
            BROWSER_CELL_DOWNLOAD_URI_SEGMENT.strip("/"),
            f"{download_id}/{filename}",
        )
        self.assert_managed_file_access(uri, organization_id)
        artifact_id = browser_cell_download_artifact_id(uri)
        size = data.size if isinstance(data, DownloadParts) else len(data)
        storage_class = await self._get_storage_class_for_org(organization_id, self.bucket, object_size_bytes=size)
        if isinstance(data, DownloadParts):
            checksum = data.checksum
            await self.async_client.put_parts_if_absent(uri, data.parts, size, checksum, storage_class)
        else:
            checksum = hashlib.sha256(data).hexdigest()
            await self.async_client.put_file_if_absent(uri, data, checksum, storage_class)
        register = register or app.DATABASE.artifacts.register_observed_session_download
        await register(
            artifact_id=artifact_id,
            organization_id=organization_id,
            browser_session_id=browser_session_id,
            uri=uri,
            checksum=checksum,
            file_size=size,
            run_id=run_id,
            observed_at=observed_at,
        )
        return artifact_id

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
        """Sync a file from local browser session to S3."""
        uri = self._build_browser_session_uri(organization_id, browser_session_id, artifact_type, remote_path, date)
        sc = await self._get_storage_class_for_org(organization_id, self.bucket)

        if artifact_type == "videos":
            # Anchor per-run clip offsets to browser close, captured before the (potentially
            # slow) compress+upload below so a long upload doesn't shift every clip window.
            recording_finalized_at = recording_finalized_at or datetime.now(timezone.utc)
            # Compress finalized Playwright recordings before upload. The raw
            # local file remains the source of truth if ffmpeg fails; the S3
            # object and artifact metadata reflect the prepared upload file.
            async with prepare_recording_for_upload(local_file_path) as prepared_upload:
                upload_file_path = prepared_upload.path
                upload_remote_path = replace_file_extension(remote_path, prepared_upload.file_extension)
                uri = self._build_browser_session_uri(
                    organization_id, browser_session_id, artifact_type, upload_remote_path, date
                )
                await self.async_client.upload_file_from_path(
                    uri, upload_file_path, storage_class=sc, raise_exception=True
                )
                # Register the uploaded recording for signed artifact serving.
                checksum = calculate_sha256_for_file(upload_file_path)
                file_size = _safe_get_file_size(upload_file_path)
                await app.ARTIFACT_MANAGER.create_browser_session_recording_artifact(
                    organization_id=organization_id,
                    browser_session_id=browser_session_id,
                    uri=uri,
                    filename=os.path.basename(upload_remote_path),
                    checksum=checksum,
                    file_size=file_size,
                )

                async def _upload_clip(run_id: str, clip_path: str, filename: str) -> str:
                    clip_uri = self._build_browser_session_uri(
                        organization_id, browser_session_id, RUN_RECORDING_PATH_SEGMENT, f"{run_id}/{filename}", date
                    )
                    await self.async_client.upload_file_from_path(clip_uri, clip_path, storage_class=sc)
                    return clip_uri

                try:
                    async with asyncio.timeout(RUN_RECORDING_CLIPS_SYNC_TIMEOUT_SECONDS):
                        await sync_run_recording_clips(
                            organization_id=organization_id,
                            browser_session_id=browser_session_id,
                            source_path=upload_file_path,
                            upload_clip=_upload_clip,
                            now=recording_finalized_at,
                        )
                except Exception:
                    LOG.warning(
                        "Run recording clip generation failed", browser_session_id=browser_session_id, exc_info=True
                    )
            return uri

        await self.async_client.upload_file_from_path(uri, local_file_path, storage_class=sc)

        if artifact_type == "downloads":
            # Register a DOWNLOAD Artifact row scoped to the session so the DB
            # is the single source of truth for both the
            # ``GET /v1/browser_sessions/{id}`` user-facing listing and the
            # agent's baseline-before/after / complete_on_download checks.
            # Partial files (``*.crdownload``) get a row too with
            # checksum=None — the agent's "still downloading" query reads
            # URI-suffix from the row. The row is dropped when Chrome's
            # atomic rename fires ``Change.deleted`` for the partial path.
            #
            # Exceptions propagate so the watcher's bounded retry in
            # ``browser_controller._watch_and_sync_directory`` can recover
            # from a transient DB outage. Both ``upload_file_from_path`` (S3
            # overwrite) and ``create_browser_session_download_artifact``
            # (idempotent on ``(session, uri)``) are safe to retry.
            is_partial = remote_path.endswith(BROWSER_DOWNLOADING_SUFFIX)
            download_checksum = None if is_partial else calculate_sha256_for_file(local_file_path)
            download_file_size = None if is_partial else _safe_get_file_size(local_file_path)
            await app.ARTIFACT_MANAGER.create_browser_session_download_artifact(
                organization_id=organization_id,
                browser_session_id=browser_session_id,
                uri=uri,
                filename=os.path.basename(remote_path),
                checksum=download_checksum,
                file_size=download_file_size,
                run_id=None if is_partial else producer_run_id,
            )
        return uri

    async def delete_browser_session_file(
        self,
        organization_id: str,
        browser_session_id: str,
        artifact_type: str,
        remote_path: str,
        date: str | None = None,
    ) -> None:
        """Delete a file from browser session storage in S3.

        For ``downloads``, also drop the matching DOWNLOAD artifact row so a
        subsequent ``GET /v1/browser_sessions/{id}`` doesn't hand out a signed
        URL that 404s. The DB delete runs before the S3 delete: if S3 fails
        we'd rather have an artifact row missing (the file simply stops being
        listed) than a row pointing at a deleted object.
        """
        uri = self._build_browser_session_uri(organization_id, browser_session_id, artifact_type, remote_path, date)
        if artifact_type == "downloads":
            try:
                await app.DATABASE.artifacts.delete_artifact_for_browser_session(
                    organization_id=organization_id,
                    browser_session_id=browser_session_id,
                    uri=uri,
                    artifact_type=ArtifactType.DOWNLOAD,
                )
            except Exception:
                LOG.warning(
                    "Failed to delete browser-session download artifact row; proceeding with S3 delete",
                    organization_id=organization_id,
                    browser_session_id=browser_session_id,
                    remote_path=remote_path,
                    exc_info=True,
                )
        await self.async_client.delete_file(uri, log_exception=True)

    async def browser_session_file_exists(
        self,
        organization_id: str,
        browser_session_id: str,
        artifact_type: str,
        remote_path: str,
        date: str | None = None,
    ) -> bool:
        """Check if a file exists in browser session storage in S3."""
        uri = self._build_browser_session_uri(organization_id, browser_session_id, artifact_type, remote_path, date)
        try:
            info = await self.async_client.get_object_info(uri)
            return info is not None
        except Exception:
            return False

    def assert_managed_file_access(self, uri: str, organization_id: str) -> None:
        try:
            parsed_uri = S3Uri(uri)
        except Exception as e:
            raise PermissionError(f"No permission to access storage URI: {uri}") from e

        # Uploads bucket: keys use {env}/{org}/ or downloads/{env}/{org}/
        if parsed_uri.bucket == settings.AWS_S3_BUCKET_UPLOADS:
            allowed_prefixes = (
                f"{settings.ENV}/{organization_id}/",
                f"{DOWNLOAD_FILE_PREFIX}/{settings.ENV}/{organization_id}/",
            )
            if key_is_org_scoped(parsed_uri.key, allowed_prefixes):
                return

        # Artifacts bucket: keys use v1/{env}/{org}/
        if parsed_uri.bucket == settings.AWS_S3_BUCKET_ARTIFACTS:
            artifact_prefix = f"{self._PATH_VERSION}/{settings.ENV}/{organization_id}/"
            if key_is_org_scoped(parsed_uri.key, (artifact_prefix,)):
                return

        raise PermissionError(f"No permission to access storage URI: {uri}")

    async def download_managed_file(self, uri: str, organization_id: str) -> bytes | None:
        """Download a managed org-scoped file from S3."""
        self.assert_managed_file_access(uri, organization_id)
        return await self.async_client.download_file(uri, log_exception=False)

    async def managed_file_size(self, uri: str, organization_id: str) -> int | None:
        self.assert_managed_file_access(uri, organization_id)
        info = await self.async_client.get_object_info(uri)
        size = info.get("ContentLength") if info else None
        return size if isinstance(size, int) else None

    async def read_managed_file_head(self, uri: str, organization_id: str, length: int) -> bytes | None:
        self.assert_managed_file_access(uri, organization_id)
        stream: S3ObjectStream | None = None
        try:
            stream = await self.async_client.open_download_stream(uri, byte_range=(0, length - 1))
            head = bytearray()
            async for chunk in stream.iter_chunks(length):
                head += chunk
                if len(head) >= length:
                    break
            return bytes(head[:length])
        except Exception as e:
            # S3 answers a ranged read of a zero-byte object with InvalidRange.
            if isinstance(e, ClientError) and e.response.get("Error", {}).get("Code") == "InvalidRange":
                return b""
            self.async_client.log_download_failure(e, uri)
            return None
        finally:
            if stream is not None:
                await stream.aclose()

    async def presign_managed_file(
        self,
        uri: str,
        organization_id: str,
        *,
        expiry_seconds: int,
        inline_content_type: str,
    ) -> str | None:
        self.assert_managed_file_access(uri, organization_id)
        urls = await self.async_client.create_presigned_urls(
            [uri],
            expires_in=expiry_seconds,
            inline_content_type=inline_content_type,
        )
        return urls[0] if urls else None

    async def file_exists(self, uri: str) -> bool:
        """Check if a file exists at the given S3 URI."""
        try:
            info = await self.async_client.get_object_info(uri)
            return info is not None
        except Exception:
            return False

    @property
    def storage_type(self) -> str:
        """Returns 's3' as the storage type."""
        return "s3"

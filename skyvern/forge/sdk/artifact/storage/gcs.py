import asyncio
import os
import uuid
from collections.abc import AsyncIterator, Awaitable, Mapping
from datetime import datetime, timezone
from functools import partial
from typing import Any, BinaryIO, TypeVar

import structlog

from skyvern.config import settings
from skyvern.constants import BROWSER_DOWNLOADING_SUFFIX, DOWNLOAD_FILE_PREFIX
from skyvern.exceptions import DownloadSaveIncompleteError
from skyvern.forge import app
from skyvern.forge.sdk.api.files import (
    calculate_sha256_for_file,
    calculate_sha256_in_thread,
    downloads_to_save,
    get_download_dir,
    get_skyvern_temp_dir,
)
from skyvern.forge.sdk.api.gcp import STORAGE_CLASS_STANDARD, GcsUri
from skyvern.forge.sdk.api.real_gcp import RealAsyncGcsStorageClient
from skyvern.forge.sdk.artifact.download_save_budget import extend_download_save_timeout
from skyvern.forge.sdk.artifact.models import Artifact, ArtifactType, LogEntityType
from skyvern.forge.sdk.artifact.storage.base import (
    FILE_EXTENTSION_MAP,
    SENSITIVE_SHARE_URL_EXPIRY_HOURS,
    BaseStorage,
    BrowserProfileSnapshot,
    BrowserSessionArtifactLookup,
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
from skyvern.forge.sdk.artifact.storage.unique_pdfs import response_deadline, settle
from skyvern.forge.sdk.artifact.utils import replace_file_extension
from skyvern.forge.sdk.models import Step
from skyvern.forge.sdk.schemas.ai_suggestions import AISuggestion
from skyvern.forge.sdk.schemas.files import FileInfo
from skyvern.forge.sdk.schemas.task_v2 import TaskV2, Thought
from skyvern.forge.sdk.schemas.workflow_runs import WorkflowRunBlock
from skyvern.utils.script_file_paths import build_script_file_storage_uri
from skyvern.webeye.video_utils import prepare_recording_for_upload

LOG = structlog.get_logger()


def _safe_get_file_size(path: str) -> int | None:
    try:
        return os.path.getsize(path)
    except OSError:
        LOG.warning("Failed to get file size", path=path, exc_info=True)
        return None


async def _get_object_info_safe(storage: "GcsStorage", uri: str, **within: Any) -> dict | None:
    try:
        return await storage.async_client.get_object_info(uri, **within)
    except Exception:
        LOG.warning("Object info retrieval failed", uri=uri, exc_info=True)
        return None


_T = TypeVar("_T")


async def _settled(work: Awaitable[_T]) -> _T:
    # A cancelled to_thread keeps its worker running, so the SDK call is awaited before the cancellation propagates.
    task = asyncio.ensure_future(work)
    try:
        return await asyncio.shield(task)
    except BaseException:
        await settle(task)
        raise


class _GcsObjectStream:
    def __init__(self, client: RealAsyncGcsStorageClient, uri: str, size: int, generation: int) -> None:
        self._client, self._uri, self._generation = client, uri, generation
        self.content_length = size

    async def iter_chunks(self, chunk_size: int) -> AsyncIterator[bytes]:
        for start in range(0, self.content_length, chunk_size):
            end = min(start + chunk_size, self.content_length) - 1
            yield await _settled(self._client.download_range(self._uri, start, end, self._generation))

    async def aclose(self) -> None:
        return None


class GcsStorage(BaseStorage, StreamingArtifactStorage):
    _PATH_VERSION = "v1"

    def __init__(
        self,
        bucket: str | None = None,
        project_id: str | None = None,
    ) -> None:
        self.async_client = RealAsyncGcsStorageClient(project_id=project_id)
        self.bucket = bucket or settings.GCS_BUCKET_ARTIFACTS

    def build_uri(self, *, organization_id: str, artifact_id: str, step: Step, artifact_type: ArtifactType) -> str:
        file_ext = FILE_EXTENTSION_MAP[artifact_type]
        return f"{self._build_base_uri(organization_id)}/{step.task_id}/{step.order:02d}_{step.retry_index}_{step.step_id}/{datetime.utcnow().isoformat()}_{artifact_id}_{artifact_type}.{file_ext}"

    async def retrieve_global_workflows(self) -> list[str]:
        uri = f"gs://{self.bucket}/{settings.ENV}/global_workflows.txt"
        data = await self.async_client.download_file(uri, log_exception=False)
        if not data:
            return []
        return [line.strip() for line in data.decode("utf-8").split("\n") if line.strip()]

    def _build_base_uri(self, organization_id: str) -> str:
        return f"gs://{self.bucket}/{self._PATH_VERSION}/{settings.ENV}/{organization_id}"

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
        """Build the GCS URI for a script file."""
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
        storage_class = await self._get_storage_class_for_org(artifact.organization_id)
        tags = await self._get_tags_for_org(artifact.organization_id)
        LOG.debug(
            "Storing artifact",
            artifact_id=artifact.artifact_id,
            organization_id=artifact.organization_id,
            uri=artifact.uri,
            storage_class=storage_class,
            tags=tags,
        )
        await self.async_client.upload_file(artifact.uri, data, storage_class=storage_class, tags=tags)

    async def _get_storage_class_for_org(self, organization_id: str | None) -> str:
        return STORAGE_CLASS_STANDARD

    async def _get_tags_for_org(self, organization_id: str) -> dict[str, str]:
        return {}

    def can_stream_artifact(self, artifact: Artifact) -> bool:
        # Content comparison reads pinned whole objects only; the content route serves retrieved bytes.
        return False

    def can_verify_artifact(self, artifact: Artifact) -> bool:
        return not artifact.bundle_key

    async def stat_artifact(self, artifact: Artifact) -> StoredObjectVersion | None:
        info = await _settled(self.async_client.get_object_info(artifact.uri, bounded=True))
        if not info or info.get("Generation") is None:
            return None
        return StoredObjectVersion(size=info["ContentLength"], etag=str(info["Generation"]))

    async def open_artifact_stream(
        self, artifact: Artifact, *, byte_range: tuple[int, int] | None = None, etag: str | None = None
    ) -> _GcsObjectStream | None:
        if etag is None or byte_range is not None:
            return None
        version = await self.stat_artifact(artifact)
        if version is None or version.etag != etag:
            return None
        return _GcsObjectStream(self.async_client, artifact.uri, version.size, int(etag))

    async def retrieve_artifact(self, artifact: Artifact) -> bytes | None:
        return await self.async_client.download_file(artifact.uri)

    async def get_share_link(self, artifact: Artifact) -> str | None:
        share_urls = await self.get_share_links([artifact])
        return share_urls[0] if share_urls else None

    async def get_share_links(self, artifacts: list[Artifact]) -> list[str] | None:
        return await presign_with_sensitive_cap(
            artifacts,
            presign=self.async_client.create_signed_urls,
            presign_sensitive=lambda uris: self.async_client.create_signed_urls(
                uris, expiry_seconds=SENSITIVE_SHARE_URL_EXPIRY_HOURS * 60 * 60
            ),
            presign_download=lambda uris: self.async_client.create_signed_urls(
                uris, attachment_filenames=[None] * len(uris)
            ),
        )

    async def store_artifact_from_path(self, artifact: Artifact, path: str) -> None:
        storage_class = await self._get_storage_class_for_org(artifact.organization_id)
        tags = await self._get_tags_for_org(artifact.organization_id)
        LOG.debug(
            "Storing artifact from path",
            artifact_id=artifact.artifact_id,
            organization_id=artifact.organization_id,
            uri=artifact.uri,
            storage_class=storage_class,
            path=path,
            tags=tags,
        )
        await self.async_client.upload_file_from_path(artifact.uri, path, storage_class=storage_class, tags=tags)

    async def save_streaming_file(self, organization_id: str, file_name: str) -> bool | None:
        from_path = f"{get_skyvern_temp_dir()}/{organization_id}/{file_name}"
        to_path = f"gs://{settings.GCS_BUCKET_SCREENSHOTS}/{settings.ENV}/{organization_id}/{file_name}"
        storage_class = await self._get_storage_class_for_org(organization_id)
        tags = await self._get_tags_for_org(organization_id)
        LOG.debug(
            "Saving streaming file",
            organization_id=organization_id,
            file_name=file_name,
            from_path=from_path,
            to_path=to_path,
            storage_class=storage_class,
            tags=tags,
        )
        await self.async_client.upload_file_from_path(to_path, from_path, storage_class=storage_class, tags=tags)
        return None

    async def get_streaming_file(self, organization_id: str, file_name: str, use_default: bool = True) -> bytes | None:
        path = f"gs://{settings.GCS_BUCKET_SCREENSHOTS}/{settings.ENV}/{organization_id}/{file_name}"
        return await self.async_client.download_file(path, log_exception=False)

    @staticmethod
    def _workflow_session_uris(organization_id: str, storage_key: str) -> tuple[str, str]:
        base = f"gs://{settings.GCS_BUCKET_BROWSER_SESSIONS}/{settings.ENV}"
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
        storage_class = await self._get_storage_class_for_org(organization_id)
        tags = await self._get_tags_for_org(organization_id)
        await store_remote_profile(
            self._workflow_session_uris(organization_id, workflow_permanent_id),
            organization_id,
            workflow_permanent_id,
            directory,
            stat=self.async_client.get_object_info,
            upload=partial(self.async_client.upload_file_from_path, storage_class=storage_class, tags=tags),
            delete=self.async_client.delete_file,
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
            download=self.async_client.download_file,
            stat=self.async_client.get_object_info,
            purpose=WORKFLOW_SESSION_ENCRYPTION_PURPOSE,
            allow_sealed_fallback=allow_sealed_fallback,
        )

    async def delete_browser_session(self, organization_id: str, workflow_permanent_id: str) -> None:
        for uri in self._workflow_session_uris(organization_id, workflow_permanent_id):
            await self.async_client.delete_file(uri)

    @staticmethod
    def _profile_uris(organization_id: str, profile_id: str) -> tuple[str, str]:
        base = f"gs://{settings.GCS_BUCKET_BROWSER_SESSIONS}/{settings.ENV}"
        return profile_archive_uris(base, organization_id, profile_id)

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
        storage_class = await self._get_storage_class_for_org(organization_id)
        tags = await self._get_tags_for_org(organization_id)

        await store_remote_profile(
            self._profile_uris(organization_id, profile_id),
            organization_id,
            profile_id,
            directory,
            stat=self.async_client.get_object_info,
            upload=partial(self.async_client.upload_file_from_path, storage_class=storage_class, tags=tags),
            delete=self.async_client.delete_file,
            require_encryption=require_encryption,
            strict_traversal=strict_traversal,
            confirm_creation=confirm_creation,
            **profile_writer_options(source_browser_type),
        )

    async def retrieve_browser_profile(self, organization_id: str, profile_id: str) -> str | None:
        snapshot = await self.retrieve_browser_profile_snapshot(organization_id, profile_id)
        return snapshot.directory if snapshot is not None else None

    async def retrieve_browser_profile_snapshot(
        self, organization_id: str, profile_id: str, *, copy: bool = False
    ) -> BrowserProfileSnapshot | None:
        return await retrieve_remote_profile(
            self._profile_uris(organization_id, profile_id),
            organization_id,
            profile_id,
            download=self.async_client.download_file,
            stat=self.async_client.get_object_info,
        )

    async def _saved_profile_info(self, organization_id: str, profile_id: str) -> dict | None:
        uri, sealed_uri = self._profile_uris(organization_id, profile_id)
        saved, _ = await find_profile_object(uri, sealed_uri, self.async_client.get_object_info)
        return saved

    async def browser_profile_exists(self, organization_id: str, profile_id: str) -> bool:
        return await self._saved_profile_info(organization_id, profile_id) is not None

    async def get_browser_profile_etag(
        self, organization_id: str, profile_id: str, *, encrypted: bool | None = None
    ) -> str | None:
        if encrypted is None and not settings.SKYVERN_ENCRYPT_BROWSER_PROFILES:
            return None
        info = await self._saved_profile_info(organization_id, profile_id)
        version = info.get("Generation") if info is not None else None
        return str(version) if version is not None else None

    async def delete_browser_profile(self, organization_id: str, profile_id: str, hard_delete: bool = False) -> None:
        # Erase legacy first so a failed deletion cannot expose stale plaintext as the current profile.
        for uri in self._profile_uris(organization_id, profile_id):
            await self.async_client.delete_file(uri)

    async def list_downloaded_files_in_browser_session(
        self, organization_id: str, browser_session_id: str
    ) -> list[str]:
        """Return GCS URIs of completed downloads. DB-backed; mirrors s3.py."""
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
        """Shared DB-backed lister with a partial-vs-final discriminator."""
        if settings.ARTIFACT_CONTENT_HMAC_KEYRING:
            try:
                artifacts = await app.DATABASE.artifacts.list_artifacts_for_browser_session_by_type(
                    browser_session_id=browser_session_id,
                    organization_id=organization_id,
                    artifact_type=ArtifactType.DOWNLOAD,
                )
            except Exception:
                LOG.warning(
                    "Failed to list browser-session download artifacts; falling back to GCS LIST",
                    organization_id=organization_id,
                    browser_session_id=browser_session_id,
                    in_progress=in_progress,
                    exc_info=True,
                )
                artifacts = None
            if artifacts is not None:
                return [a.uri for a in artifacts if a.uri and a.uri.endswith(BROWSER_DOWNLOADING_SUFFIX) == in_progress]

        uri = f"gs://{settings.GCS_BUCKET_ARTIFACTS}/v1/{settings.ENV}/{organization_id}/browser_sessions/{browser_session_id}/downloads"
        files = [f"gs://{settings.GCS_BUCKET_ARTIFACTS}/{file}" for file in await self.async_client.list_files(uri=uri)]
        return [f for f in files if f.endswith(BROWSER_DOWNLOADING_SUFFIX) == in_progress]

    async def get_shared_downloaded_files_in_browser_session(
        self,
        organization_id: str,
        browser_session_id: str,
        *,
        artifact_lookup: BrowserSessionArtifactLookup | None = None,
    ) -> list[FileInfo]:
        # Artifact-first when the keyring is configured. Unlike S3, GCS still lists blobs when there are no rows.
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
                    "Failed to look up browser-session download artifacts; falling back to signed URLs",
                    organization_id=organization_id,
                    browser_session_id=browser_session_id,
                    exc_info=True,
                )
                artifacts = []
            # Filter out in-progress partials — user-facing listing must only
            # show completed downloads.
            artifacts = [a for a in artifacts if a.uri and not a.uri.endswith(BROWSER_DOWNLOADING_SUFFIX)]
            if artifacts:
                return await _file_infos_from_download_artifacts(artifacts)

        return await self._get_shared_downloaded_files_in_browser_session_via_listing(
            organization_id=organization_id, browser_session_id=browser_session_id
        )

    async def _get_shared_downloaded_files_in_browser_session_via_listing(
        self, *, organization_id: str, browser_session_id: str
    ) -> list[FileInfo]:
        # Direct GCS LIST: legacy fallback for sessions pre-cutover.
        # ``list_downloaded_files_in_browser_session`` is now DB-backed, so
        # we can't reuse it here.
        listing_uri = f"gs://{settings.GCS_BUCKET_ARTIFACTS}/v1/{settings.ENV}/{organization_id}/browser_sessions/{browser_session_id}/downloads"
        object_keys = [
            f"gs://{settings.GCS_BUCKET_ARTIFACTS}/{file}"
            for file in await self.async_client.list_files(uri=listing_uri)
            if not file.endswith(BROWSER_DOWNLOADING_SUFFIX)
        ]
        if len(object_keys) == 0:
            return []

        file_infos: list[FileInfo] = []
        for key in object_keys:
            metadata = {}
            modified_at: datetime | None = None
            content_length: int | None = None
            # Get metadata (including checksum)
            object_info = await _get_object_info_safe(self, key)
            if object_info:
                metadata = object_info.get("Metadata", {})
                modified_at = object_info.get("LastModified")
                content_length = object_info.get("ContentLength")

            # Create FileInfo object
            filename = metadata.get("original_filename", os.path.basename(key)) if metadata else os.path.basename(key)
            checksum = metadata.get("sha256_checksum") if metadata else None

            signed_urls = await self.async_client.create_signed_urls([key], attachment_filenames=[filename])
            if not signed_urls:
                continue

            file_info = FileInfo(
                url=signed_urls[0],
                checksum=checksum,
                filename=filename,
                file_size=content_length,
                modified_at=modified_at,
            )
            file_infos.append(file_info)

        return file_infos

    async def list_downloading_files_in_browser_session(
        self, organization_id: str, browser_session_id: str
    ) -> list[str]:
        """Return GCS URIs of in-progress (``*.crdownload``) downloads. DB-backed."""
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

        Artifact-first when the keyring is configured. Unlike S3, falls back to
        direct GCS LIST + signed URLs when there are no rows, as well as when the
        lookup raises or the keyring is unset (OSS default).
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
                    "Failed to look up browser-session recording artifacts; falling back to signed URLs",
                    organization_id=organization_id,
                    browser_session_id=browser_session_id,
                    exc_info=True,
                )
                artifacts = []
            artifacts = [
                a for a in artifacts if a.uri and (a.uri.lower().endswith(".webm") or a.uri.lower().endswith(".mp4"))
            ]
            if artifacts:
                file_infos = await _file_infos_from_artifacts(artifacts, artifact_type=ArtifactType.RECORDING)
                file_infos.sort(key=lambda f: (f.modified_at is not None, f.modified_at), reverse=True)
                return file_infos

        return await self._get_shared_recordings_in_browser_session_via_listing(
            organization_id=organization_id, browser_session_id=browser_session_id
        )

    async def _get_shared_recordings_in_browser_session_via_listing(
        self, *, organization_id: str, browser_session_id: str
    ) -> list[FileInfo]:
        # Direct GCS LIST: legacy fallback for pre-cutover sessions and
        # OSS deployments without a keyring.
        listing_uri = f"gs://{settings.GCS_BUCKET_ARTIFACTS}/v1/{settings.ENV}/{organization_id}/browser_sessions/{browser_session_id}/videos"
        object_keys = [
            f"gs://{settings.GCS_BUCKET_ARTIFACTS}/{file}"
            for file in await self.async_client.list_files(uri=listing_uri)
        ]
        if len(object_keys) == 0:
            return []

        file_infos: list[FileInfo] = []
        for key in object_keys:
            # Playwright's record_video_dir should only contain .webm files.
            # Filter defensively in case of unexpected files.
            key_lower = key.lower()
            if not (key_lower.endswith(".webm") or key_lower.endswith(".mp4")):
                LOG.warning(
                    "Skipping recording file with unsupported extension",
                    uri=key,
                    organization_id=organization_id,
                    browser_session_id=browser_session_id,
                )
                continue

            metadata = {}
            modified_at: datetime | None = None
            content_length: int | None = None
            # Get metadata (including checksum)
            object_info = await _get_object_info_safe(self, key)
            if object_info:
                metadata = object_info.get("Metadata", {})
                modified_at = object_info.get("LastModified")
                content_length = object_info.get("ContentLength")

            # Skip zero-byte objects (if any incomplete uploads)
            if content_length == 0:
                continue

            # Create FileInfo object
            filename = os.path.basename(key)
            checksum = metadata.get("sha256_checksum") if metadata else None

            # Get signed URL
            signed_urls = await self.async_client.create_signed_urls([key])
            if not signed_urls:
                continue

            file_info = FileInfo(
                url=signed_urls[0],
                checksum=checksum,
                filename=metadata.get("original_filename", filename) if metadata else filename,
                file_size=content_length,
                modified_at=modified_at,
            )
            file_infos.append(file_info)

        # Prefer the newest recording first (GCS list order is not guaranteed).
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
        storage_class = await self._get_storage_class_for_org(organization_id)
        tags = await self._get_tags_for_org(organization_id)
        base_uri = (
            f"gs://{settings.GCS_BUCKET_UPLOADS}/{DOWNLOAD_FILE_PREFIX}/{settings.ENV}/{organization_id}/{run_id}"
        )

        await self._save_downloaded_files_from_local(
            organization_id=organization_id,
            base_uri=base_uri,
            run_id=run_id,
            storage_class=storage_class,
            tags=tags,
            attempt_number=attempt_number,
            files=files,
        )

    async def _save_downloaded_files_from_local(
        self,
        organization_id: str,
        base_uri: str,
        run_id: str | None,
        storage_class: str,
        tags: dict[str, str] | None,
        attempt_number: int | None = None,
        files: Mapping[str, str] | None = None,
    ) -> None:
        """Save files from local download directory to GCS."""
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
                await self._list_download_artifacts_safe(organization_id=organization_id, run_id=run_id)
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
            # GCS custom metadata values must be ASCII (sent as HTTP headers);
            # preserve the full filename via the object path / Artifact URI instead.
            metadata: dict[str, str] = {"sha256_checksum": checksum}
            if file.isascii():
                metadata["original_filename"] = file
            # Catch upload failures so we never create an Artifact row for
            # bytes that didn't actually land in storage.
            try:
                await self.async_client.upload_file_from_path(
                    uri=uri,
                    file_path=fpath,
                    metadata=metadata,
                    storage_class=storage_class,
                    tags=tags,
                )
            except Exception:
                LOG.warning(
                    "Skipping downloaded file — GCS upload failed",
                    file=file,
                    organization_id=organization_id,
                    run_id=run_id,
                    exc_info=True,
                )
                skipped_files.append(file)
                continue

            # Register the file as an Artifact so GET run output can serve it via
            # the signed /v1/artifacts/{id}/content endpoint. Persist the SHA-256 we already
            # computed so retrieval doesn't need an extra object HEAD per file.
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
                        "Failed to register downloaded file as artifact; falling back to signed URLs for retrieval",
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
        # Artifact-first when the keyring is configured. Unlike S3, GCS lists blobs when the keyring is unset or
        # the run has no artifact rows, so files saved before rows existed stay reachable.
        download_artifacts: list[Artifact] | None = None
        if run_id is not None and settings.ARTIFACT_CONTENT_HMAC_KEYRING:
            download_artifacts = await self._list_download_artifacts_safe(
                organization_id=organization_id, run_id=run_id
            )
            download_artifacts = dedupe_run_scoped_download_artifacts(
                download_artifacts, attempt_started_at=attempt_started_at
            )
            if download_artifacts:
                return await _file_infos_from_download_artifacts(download_artifacts)

        return await self._get_downloaded_files_via_blob_listing(
            organization_id=organization_id,
            run_id=run_id,
            download_artifacts=download_artifacts,
        )

    async def _list_download_artifacts_safe(self, *, organization_id: str, run_id: str) -> list[Artifact]:
        try:
            return await app.DATABASE.artifacts.list_artifacts_for_run_by_type(
                run_id=run_id,
                organization_id=organization_id,
                artifact_type=ArtifactType.DOWNLOAD,
            )
        except Exception:
            LOG.warning(
                "Failed to look up download artifacts; falling back to signed URLs",
                organization_id=organization_id,
                run_id=run_id,
                exc_info=True,
            )
            return []

    async def _get_downloaded_files_via_blob_listing(
        self,
        *,
        organization_id: str,
        run_id: str | None,
        download_artifacts: list[Artifact] | None = None,
    ) -> list[FileInfo]:
        if download_artifacts is None and run_id is not None:
            download_artifacts = await self._list_download_artifacts_safe(
                organization_id=organization_id,
                run_id=run_id,
            )
        artifacts_by_uri = {artifact.uri: artifact for artifact in download_artifacts or []}
        uri = f"gs://{settings.GCS_BUCKET_UPLOADS}/{DOWNLOAD_FILE_PREFIX}/{settings.ENV}/{organization_id}/{run_id}"
        # Only a timeline response declares a deadline; every other listing keeps the client's own request options.
        deadline = response_deadline.get()
        within: dict[str, Any] = {} if deadline is None else {"deadline": deadline}
        object_keys = await self.async_client.list_files(uri=uri, **within)
        if len(object_keys) == 0:
            return []

        file_infos: list[FileInfo] = []
        for key in object_keys:
            if key.endswith(BROWSER_DOWNLOADING_SUFFIX):
                continue
            object_uri = f"gs://{settings.GCS_BUCKET_UPLOADS}/{key}"

            metadata = {}
            content_length: int | None = None
            blob_modified_at = None
            object_info = await _get_object_info_safe(self, object_uri, **within)
            if object_info:
                metadata = object_info.get("Metadata", {})
                content_length = object_info.get("ContentLength")
                blob_modified_at = object_info.get("LastModified")
            filename = os.path.basename(key)
            checksum = metadata.get("sha256_checksum") if metadata else None
            display_name = metadata.get("original_filename", filename) if metadata else filename
            artifact = artifacts_by_uri.get(object_uri)

            signed_urls = await self.async_client.create_signed_urls(
                [object_uri], attachment_filenames=[display_name], **within
            )
            if not signed_urls:
                continue

            file_infos.append(
                FileInfo(
                    url=signed_urls[0],
                    checksum=checksum,
                    filename=display_name,
                    file_size=content_length,
                    modified_at=artifact.modified_at if artifact is not None else blob_modified_at,
                    artifact_id=artifact.artifact_id if artifact is not None else None,
                )
            )

        return file_infos

    async def save_legacy_file(
        self, *, organization_id: str, filename: str, fileObj: BinaryIO
    ) -> tuple[str, str] | None:
        todays_date = datetime.now(tz=timezone.utc).strftime("%Y-%m-%d")
        bucket = settings.GCS_BUCKET_UPLOADS
        storage_class = await self._get_storage_class_for_org(organization_id)
        tags = await self._get_tags_for_org(organization_id)
        # First try uploading with original filename
        try:
            sanitized_filename = os.path.basename(filename)  # Remove any path components
            gcs_uri = f"gs://{bucket}/{settings.ENV}/{organization_id}/{todays_date}/{sanitized_filename}"
            uploaded_uri = await self.async_client.upload_file_stream(
                gcs_uri, fileObj, storage_class=storage_class, tags=tags
            )
        except Exception:
            LOG.error("Failed to upload file to GCS", exc_info=True)
            uploaded_uri = None

        # If upload fails, try again with UUID prefix
        if not uploaded_uri:
            uuid_prefixed_filename = f"{str(uuid.uuid4())}_{filename}"
            gcs_uri = f"gs://{bucket}/{settings.ENV}/{organization_id}/{todays_date}/{uuid_prefixed_filename}"
            fileObj.seek(0)  # Reset file pointer
            uploaded_uri = await self.async_client.upload_file_stream(
                gcs_uri, fileObj, storage_class=storage_class, tags=tags
            )

        if not uploaded_uri:
            LOG.error(
                "Failed to upload file to GCS after retrying with UUID prefix",
                organization_id=organization_id,
                storage_class=storage_class,
                filename=filename,
                exc_info=True,
            )
            return None
        LOG.debug(
            "Legacy file upload",
            organization_id=organization_id,
            storage_class=storage_class,
            filename=filename,
            uploaded_uri=uploaded_uri,
        )
        # Generate a signed URL for the uploaded file
        signed_urls = await self.async_client.create_signed_urls([uploaded_uri], attachment_filenames=[None])
        if not signed_urls:
            LOG.error(
                "Failed to create signed URL for uploaded file",
                organization_id=organization_id,
                storage_class=storage_class,
                uploaded_uri=uploaded_uri,
                filename=filename,
                exc_info=True,
            )
            return None
        return signed_urls[0], uploaded_uri

    async def delete_legacy_file(self, *, organization_id: str, uri: str) -> None:
        self.assert_managed_file_access(uri, organization_id)
        await self.async_client.delete_file(uri)

    def _build_browser_session_uri(
        self,
        organization_id: str,
        browser_session_id: str,
        artifact_type: str,
        remote_path: str,
        date: str | None = None,
    ) -> str:
        """Build the GCS URI for a browser session file."""
        base = f"gs://{self.bucket}/{self._PATH_VERSION}/{settings.ENV}/{organization_id}/browser_sessions/{browser_session_id}/{artifact_type}"
        if date:
            return f"{base}/{date}/{remote_path}"
        return f"{base}/{remote_path}"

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
    ) -> str:
        """Sync a file from local browser session to GCS."""
        uri = self._build_browser_session_uri(organization_id, browser_session_id, artifact_type, remote_path, date)
        storage_class = await self._get_storage_class_for_org(organization_id)
        tags = await self._get_tags_for_org(organization_id)

        if artifact_type == "videos":
            # Anchor per-run clip offsets to browser close, captured before the
            # potentially slow prepare+upload below so upload time does not shift clips.
            recording_finalized_at = recording_finalized_at or datetime.now(timezone.utc)
            async with prepare_recording_for_upload(local_file_path) as prepared_upload:
                upload_file_path = prepared_upload.path
                upload_remote_path = replace_file_extension(remote_path, prepared_upload.file_extension)
                uri = self._build_browser_session_uri(
                    organization_id, browser_session_id, artifact_type, upload_remote_path, date
                )
                await self.async_client.upload_file_from_path(
                    uri, upload_file_path, storage_class=storage_class, tags=tags
                )

                # See s3.py for recording artifact fallback rationale.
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
                    await self.async_client.upload_file_from_path(
                        clip_uri, clip_path, storage_class=storage_class, tags=tags
                    )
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

        await self.async_client.upload_file_from_path(uri, local_file_path, storage_class=storage_class, tags=tags)

        if artifact_type == "downloads":
            # See s3.py — DB is the single source of truth for the user-facing
            # listing and the agent's baseline / complete_on_download checks.
            # Partials get a row with checksum=None; the row is dropped on
            # Chrome's atomic-rename ``Change.deleted`` event. Exceptions
            # propagate so the watcher's bounded retry can recover from a
            # transient DB outage — both ops are idempotent.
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
        """Delete a file from browser session storage in GCS.

        For ``downloads``, also drop the matching DOWNLOAD artifact row so a
        subsequent ``GET /v1/browser_sessions/{id}`` doesn't hand out a signed
        URL that 404s. Mirrors the S3 implementation.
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
                    "Failed to delete browser-session download artifact row; proceeding with GCS delete",
                    organization_id=organization_id,
                    browser_session_id=browser_session_id,
                    remote_path=remote_path,
                    exc_info=True,
                )
        await self.async_client.delete_file(uri)

    async def browser_session_file_exists(
        self,
        organization_id: str,
        browser_session_id: str,
        artifact_type: str,
        remote_path: str,
        date: str | None = None,
    ) -> bool:
        """Check if a file exists in browser session storage in GCS."""
        uri = self._build_browser_session_uri(organization_id, browser_session_id, artifact_type, remote_path, date)
        try:
            info = await self.async_client.get_object_info(uri)
            return info is not None
        except Exception:
            return False

    def assert_managed_file_access(self, uri: str, organization_id: str) -> None:
        try:
            parsed_uri = GcsUri(uri)
        except Exception as e:
            raise PermissionError(f"No permission to access storage URI: {uri}") from e

        # Uploads bucket: object paths use {env}/{org}/ or downloads/{env}/{org}/
        if parsed_uri.bucket == settings.GCS_BUCKET_UPLOADS:
            allowed_prefixes = (
                f"{settings.ENV}/{organization_id}/",
                f"{DOWNLOAD_FILE_PREFIX}/{settings.ENV}/{organization_id}/",
            )
            if key_is_org_scoped(parsed_uri.object_path, allowed_prefixes):
                return

        # Artifacts bucket: object paths use v1/{env}/{org}/
        if parsed_uri.bucket == settings.GCS_BUCKET_ARTIFACTS:
            artifact_prefix = f"{self._PATH_VERSION}/{settings.ENV}/{organization_id}/"
            if key_is_org_scoped(parsed_uri.object_path, (artifact_prefix,)):
                return

        raise PermissionError(f"No permission to access storage URI: {uri}")

    async def download_managed_file(self, uri: str, organization_id: str) -> bytes | None:
        """Download a managed org-scoped file from GCS."""
        self.assert_managed_file_access(uri, organization_id)
        return await self.async_client.download_file(uri, log_exception=False)

    async def managed_file_size(self, uri: str, organization_id: str) -> int | None:
        self.assert_managed_file_access(uri, organization_id)
        info = await self.async_client.get_object_info(uri)
        size = info.get("ContentLength") if info else None
        return size if isinstance(size, int) else None

    async def read_managed_file_head(self, uri: str, organization_id: str, length: int) -> bytes | None:
        self.assert_managed_file_access(uri, organization_id)
        head = await self.async_client.download_file(uri, log_exception=False, length=length)
        if head is None:
            LOG.warning("GCS managed file head read failed", uri=uri)
        return head

    async def presign_managed_file(
        self,
        uri: str,
        organization_id: str,
        *,
        expiry_seconds: int,
        inline_content_type: str,
    ) -> str | None:
        self.assert_managed_file_access(uri, organization_id)
        urls = await self.async_client.create_signed_urls(
            [uri],
            expiry_seconds=expiry_seconds,
            inline_content_type=inline_content_type,
        )
        return urls[0] if urls else None

    async def file_exists(self, uri: str) -> bool:
        """Check if a file exists at the given GCS URI."""
        try:
            info = await self.async_client.get_object_info(uri)
            return info is not None
        except Exception:
            return False

    @property
    def storage_type(self) -> str:
        """Returns 'gcs' as the storage type."""
        return "gcs"

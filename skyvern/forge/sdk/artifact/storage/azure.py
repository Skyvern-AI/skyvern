import hashlib
import os
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Any, BinaryIO

import structlog

from skyvern.config import settings
from skyvern.constants import BROWSER_CELL_DOWNLOAD_URI_SEGMENT, BROWSER_DOWNLOADING_SUFFIX, DOWNLOAD_FILE_PREFIX
from skyvern.exceptions import DownloadSaveIncompleteError
from skyvern.forge import app
from skyvern.forge.sdk.api.azure import AzureUri, StandardBlobTier
from skyvern.forge.sdk.api.files import (
    calculate_sha256_for_file,
    calculate_sha256_in_thread,
    downloads_to_save,
    get_download_dir,
    get_skyvern_temp_dir,
)
from skyvern.forge.sdk.api.real_azure import RealAsyncAzureStorageClient
from skyvern.forge.sdk.artifact.download_save_budget import extend_download_save_timeout
from skyvern.forge.sdk.artifact.models import Artifact, ArtifactType, LogEntityType
from skyvern.forge.sdk.artifact.storage.base import (
    FILE_EXTENTSION_MAP,
    SENSITIVE_SHARE_URL_EXPIRY_HOURS,
    BaseStorage,
    BrowserProfileSnapshot,
    BrowserSessionArtifactLookup,
    DownloadParts,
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
from skyvern.forge.sdk.artifact.storage.run_recording_clips import RUN_RECORDING_PATH_SEGMENT, sync_run_recording_clips
from skyvern.forge.sdk.artifact.utils import (
    browser_cell_download_artifact_id,
    is_browser_cell_download_artifact,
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


def _safe_get_file_size(path: str) -> int | None:
    try:
        return os.path.getsize(path)
    except OSError:
        LOG.warning("Failed to get file size", path=path, exc_info=True)
        return None


async def _get_object_info_safe(storage: "AzureStorage", uri: str) -> dict | None:
    try:
        return await storage.async_client.get_object_info(uri)
    except Exception:
        LOG.warning("Object info retrieval failed", uri=uri, exc_info=True)
        return None


class _AzureBlobStream:
    def __init__(self, download: Any) -> None:
        self._download = download
        self.content_length: int = download.size

    async def iter_chunks(self, chunk_size: int) -> AsyncIterator[bytes]:
        # The SDK sets the size of each ranged read; every one is conditioned on the pinned ETag.
        async for chunk in self._download.chunks():
            yield chunk

    async def aclose(self) -> None:
        return None


class AzureStorage(BaseStorage, StreamingArtifactStorage):
    _PATH_VERSION = "v1"

    def __init__(
        self,
        container: str | None = None,
        account_name: str | None = None,
        account_key: str | None = None,
    ) -> None:
        self.async_client = RealAsyncAzureStorageClient(account_name=account_name, account_key=account_key)
        self.container = container or settings.AZURE_STORAGE_CONTAINER_ARTIFACTS

    def build_uri(self, *, organization_id: str, artifact_id: str, step: Step, artifact_type: ArtifactType) -> str:
        file_ext = FILE_EXTENTSION_MAP[artifact_type]
        return f"{self._build_base_uri(organization_id)}/{step.task_id}/{step.order:02d}_{step.retry_index}_{step.step_id}/{datetime.utcnow().isoformat()}_{artifact_id}_{artifact_type}.{file_ext}"

    async def retrieve_global_workflows(self) -> list[str]:
        uri = f"azure://{self.container}/{settings.ENV}/global_workflows.txt"
        data = await self.async_client.download_file(uri, log_exception=False)
        if not data:
            return []
        return [line.strip() for line in data.decode("utf-8").split("\n") if line.strip()]

    def _build_base_uri(self, organization_id: str) -> str:
        return f"azure://{self.container}/{self._PATH_VERSION}/{settings.ENV}/{organization_id}"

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
        """Build the Azure URI for a script file."""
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
        tier = await self._get_storage_tier_for_org(artifact.organization_id)
        tags = await self._get_tags_for_org(artifact.organization_id)
        LOG.debug(
            "Storing artifact",
            artifact_id=artifact.artifact_id,
            organization_id=artifact.organization_id,
            uri=artifact.uri,
            storage_tier=tier,
            tags=tags,
        )
        await self.async_client.upload_file(artifact.uri, data, tier=tier, tags=tags)

    async def _get_storage_tier_for_org(self, organization_id: str) -> StandardBlobTier:
        return StandardBlobTier.HOT

    async def _get_tags_for_org(self, organization_id: str) -> dict[str, str]:
        return {}

    def can_stream_artifact(self, artifact: Artifact) -> bool:
        # Content comparison reads pinned whole objects only; the content route serves retrieved bytes.
        return False

    def can_verify_artifact(self, artifact: Artifact) -> bool:
        return not artifact.bundle_key

    async def stat_artifact(self, artifact: Artifact) -> StoredObjectVersion | None:
        props = await self.async_client.get_blob_properties(artifact.uri)
        return StoredObjectVersion(size=props["size"], etag=props["etag"]) if props else None

    async def open_artifact_stream(
        self, artifact: Artifact, *, byte_range: tuple[int, int] | None = None, etag: str | None = None
    ) -> _AzureBlobStream | None:
        if byte_range is not None or etag is None:
            return None
        return _AzureBlobStream(await self.async_client.open_blob_download(artifact.uri, etag))

    async def retrieve_artifact(self, artifact: Artifact) -> bytes | None:
        if is_browser_cell_download_artifact(artifact.artifact_id, artifact.uri):
            self.assert_managed_file_access(artifact.uri, artifact.organization_id)
        return await self.async_client.download_file(artifact.uri)

    async def retrieve_artifact_to_path(self, artifact: Artifact, path: Path) -> bool:
        if not is_browser_cell_download_artifact(artifact.artifact_id, artifact.uri):
            return await super().retrieve_artifact_to_path(artifact, path)
        self.assert_managed_file_access(artifact.uri, artifact.organization_id)
        return await self.async_client.download_file_to_path(artifact.uri, path)

    async def get_share_link(self, artifact: Artifact) -> str | None:
        share_urls = await self.get_share_links([artifact])
        return share_urls[0] if share_urls else None

    async def get_share_links(self, artifacts: list[Artifact]) -> list[str] | None:
        return await presign_with_sensitive_cap(
            artifacts,
            presign=self.async_client.create_sas_urls,
            presign_sensitive=lambda uris: self.async_client.create_sas_urls(
                uris, expiry_seconds=SENSITIVE_SHARE_URL_EXPIRY_HOURS * 60 * 60
            ),
            presign_download=lambda uris: self.async_client.create_sas_urls(
                uris, attachment_filenames=[None] * len(uris)
            ),
        )

    async def store_artifact_from_path(self, artifact: Artifact, path: str) -> None:
        tier = await self._get_storage_tier_for_org(artifact.organization_id)
        tags = await self._get_tags_for_org(artifact.organization_id)
        LOG.debug(
            "Storing artifact from path",
            artifact_id=artifact.artifact_id,
            organization_id=artifact.organization_id,
            uri=artifact.uri,
            storage_tier=tier,
            path=path,
            tags=tags,
        )
        await self.async_client.upload_file_from_path(artifact.uri, path, tier=tier, tags=tags)

    async def save_streaming_file(self, organization_id: str, file_name: str) -> bool | None:
        from_path = f"{get_skyvern_temp_dir()}/{organization_id}/{file_name}"
        to_path = f"azure://{settings.AZURE_STORAGE_CONTAINER_SCREENSHOTS}/{settings.ENV}/{organization_id}/{file_name}"
        tier = await self._get_storage_tier_for_org(organization_id)
        tags = await self._get_tags_for_org(organization_id)
        LOG.debug(
            "Saving streaming file",
            organization_id=organization_id,
            file_name=file_name,
            from_path=from_path,
            to_path=to_path,
            storage_tier=tier,
            tags=tags,
        )
        await self.async_client.upload_file_from_path(to_path, from_path, tier=tier, tags=tags)
        return None

    async def get_streaming_file(self, organization_id: str, file_name: str, use_default: bool = True) -> bytes | None:
        path = f"azure://{settings.AZURE_STORAGE_CONTAINER_SCREENSHOTS}/{settings.ENV}/{organization_id}/{file_name}"
        return await self.async_client.download_file(path, log_exception=False)

    @staticmethod
    def _workflow_session_uris(organization_id: str, storage_key: str) -> tuple[str, str]:
        base = f"azure://{settings.AZURE_STORAGE_CONTAINER_BROWSER_SESSIONS}/{settings.ENV}"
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
        tier = await self._get_storage_tier_for_org(organization_id)
        tags = await self._get_tags_for_org(organization_id)
        await store_remote_profile(
            self._workflow_session_uris(organization_id, workflow_permanent_id),
            organization_id,
            workflow_permanent_id,
            directory,
            stat=self.async_client.get_object_info,
            upload=partial(self.async_client.upload_file_from_path, tier=tier, tags=tags),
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
        base = f"azure://{settings.AZURE_STORAGE_CONTAINER_BROWSER_SESSIONS}/{settings.ENV}"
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
        tier = await self._get_storage_tier_for_org(organization_id)
        tags = await self._get_tags_for_org(organization_id)

        await store_remote_profile(
            self._profile_uris(organization_id, profile_id),
            organization_id,
            profile_id,
            directory,
            stat=self.async_client.get_object_info,
            upload=partial(self.async_client.upload_file_from_path, tier=tier, tags=tags),
            delete=self.async_client.delete_file,
            require_encryption=require_encryption,
            strict_traversal=strict_traversal,
            **profile_writer_options(source_browser_type),
            confirm_creation=confirm_creation,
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
        version = info.get("ETag") if info is not None else None
        return str(version) if version is not None else None

    async def delete_browser_profile(self, organization_id: str, profile_id: str, hard_delete: bool = False) -> None:
        # Erase legacy first so a failed deletion cannot expose stale plaintext as the current profile.
        for uri in self._profile_uris(organization_id, profile_id):
            await self.async_client.delete_file(uri)

    async def list_downloaded_files_in_browser_session(
        self, organization_id: str, browser_session_id: str
    ) -> list[str]:
        """Return Azure URIs of completed downloads. DB-backed; mirrors s3.py."""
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
                    "Failed to list browser-session download artifacts; falling back to Azure LIST",
                    organization_id=organization_id,
                    browser_session_id=browser_session_id,
                    in_progress=in_progress,
                    exc_info=True,
                )
                artifacts = None
            if artifacts is not None:
                return [a.uri for a in artifacts if a.uri and a.uri.endswith(BROWSER_DOWNLOADING_SUFFIX) == in_progress]

        uri = f"azure://{settings.AZURE_STORAGE_CONTAINER_ARTIFACTS}/v1/{settings.ENV}/{organization_id}/browser_sessions/{browser_session_id}/downloads"
        files = [
            f"azure://{settings.AZURE_STORAGE_CONTAINER_ARTIFACTS}/{file}"
            for file in await self.async_client.list_files(uri=uri)
        ]
        return [f for f in files if f.endswith(BROWSER_DOWNLOADING_SUFFIX) == in_progress]

    async def get_shared_downloaded_files_in_browser_session(
        self,
        organization_id: str,
        browser_session_id: str,
        *,
        artifact_lookup: BrowserSessionArtifactLookup | None = None,
    ) -> list[FileInfo]:
        # Artifact-first when the keyring is configured. Unlike S3, Azure still lists blobs when there are no rows.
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
                    "Failed to look up browser-session download artifacts; falling back to SAS URLs",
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
        # Direct Azure LIST: legacy fallback for sessions pre-cutover.
        # ``list_downloaded_files_in_browser_session`` is now DB-backed, so
        # we can't reuse it here.
        listing_uri = f"azure://{settings.AZURE_STORAGE_CONTAINER_ARTIFACTS}/v1/{settings.ENV}/{organization_id}/browser_sessions/{browser_session_id}/downloads"
        object_keys = [
            f"azure://{settings.AZURE_STORAGE_CONTAINER_ARTIFACTS}/{file}"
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

            sas_urls = await self.async_client.create_sas_urls([key], attachment_filenames=[filename])
            if not sas_urls:
                continue

            file_info = FileInfo(
                url=sas_urls[0],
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
        """Return Azure URIs of in-progress (``*.crdownload``) downloads. DB-backed."""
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
        direct Azure LIST + SAS URLs when there are no rows, as well as when the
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
                    "Failed to look up browser-session recording artifacts; falling back to SAS URLs",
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

        # Legacy fallback: keyring unset, DB raised, or session pre-cutover
        # with no rows at all. SKY-9286: drop entirely after the bake-in
        # window (target 2026-05-03) — every call here is a billable
        # ListBlobs request.
        return await self._get_shared_recordings_in_browser_session_via_listing(
            organization_id=organization_id, browser_session_id=browser_session_id
        )

    async def _get_shared_recordings_in_browser_session_via_listing(
        self, *, organization_id: str, browser_session_id: str
    ) -> list[FileInfo]:
        # Direct Azure LIST: legacy fallback for pre-cutover sessions and
        # OSS deployments without a keyring.
        # SKY-9286: scheduled for removal once production sessions all have
        # rows — every call here is a billable ListBlobs request.
        listing_uri = f"azure://{settings.AZURE_STORAGE_CONTAINER_ARTIFACTS}/v1/{settings.ENV}/{organization_id}/browser_sessions/{browser_session_id}/videos"
        object_keys = [
            f"azure://{settings.AZURE_STORAGE_CONTAINER_ARTIFACTS}/{file}"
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

            # Get SAS URL
            sas_urls = await self.async_client.create_sas_urls([key])
            if not sas_urls:
                continue

            file_info = FileInfo(
                url=sas_urls[0],
                checksum=checksum,
                filename=metadata.get("original_filename", filename) if metadata else filename,
                file_size=content_length,
                modified_at=modified_at,
            )
            file_infos.append(file_info)

        # Prefer the newest recording first (Azure list order is not guaranteed).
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
        tier = await self._get_storage_tier_for_org(organization_id)
        tags = await self._get_tags_for_org(organization_id)
        base_uri = f"azure://{settings.AZURE_STORAGE_CONTAINER_UPLOADS}/{DOWNLOAD_FILE_PREFIX}/{settings.ENV}/{organization_id}/{run_id}"

        await self._save_downloaded_files_from_local(
            organization_id=organization_id,
            base_uri=base_uri,
            run_id=run_id,
            tier=tier,
            tags=tags,
            attempt_number=attempt_number,
            files=files,
        )

    async def _save_downloaded_files_from_local(
        self,
        organization_id: str,
        base_uri: str,
        run_id: str | None,
        tier: StandardBlobTier,
        tags: dict[str, str] | None,
        attempt_number: int | None = None,
        files: Mapping[str, str] | None = None,
    ) -> None:
        """Save files from local download directory to Azure."""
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
            # Azure Blob metadata values must be ASCII; preserve the full
            # filename via the blob path / Artifact URI instead.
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
                    tier=tier,
                    tags=tags,
                )
            except Exception:
                LOG.warning(
                    "Skipping downloaded file — Azure upload failed",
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
            # extra blob HEAD per file.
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
                        "Failed to register downloaded file as artifact; falling back to SAS URLs for retrieval",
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
        # Artifact-first when the keyring is configured. Unlike S3, Azure lists blobs when the keyring is unset or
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
                "Failed to look up download artifacts; falling back to SAS URLs",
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
        file_infos: list[FileInfo] = []
        for cell_artifact in download_artifacts or []:
            if cell_artifact.browser_session_id is None or not is_browser_cell_download_artifact(
                cell_artifact.artifact_id, cell_artifact.uri
            ):
                continue
            self.assert_managed_file_access(cell_artifact.uri, organization_id)
            cell_filename = cell_artifact.download_filename or os.path.basename(cell_artifact.uri)
            cell_urls = await self.async_client.create_sas_urls(
                [cell_artifact.uri], attachment_filenames=[cell_filename]
            )
            if cell_urls:
                file_infos.append(
                    FileInfo(
                        url=cell_urls[0],
                        checksum=cell_artifact.checksum,
                        filename=cell_filename,
                        file_size=cell_artifact.file_size,
                        modified_at=cell_artifact.modified_at,
                        artifact_id=cell_artifact.artifact_id,
                    )
                )
        uri = f"azure://{settings.AZURE_STORAGE_CONTAINER_UPLOADS}/{DOWNLOAD_FILE_PREFIX}/{settings.ENV}/{organization_id}/{run_id}"
        object_keys = await self.async_client.list_files(uri=uri)
        for key in object_keys:
            if key.endswith(BROWSER_DOWNLOADING_SUFFIX):
                continue
            object_uri = f"azure://{settings.AZURE_STORAGE_CONTAINER_UPLOADS}/{key}"

            metadata = {}
            content_length: int | None = None
            blob_modified_at = None
            object_info = await _get_object_info_safe(self, object_uri)
            if object_info:
                metadata = object_info.get("Metadata", {})
                content_length = object_info.get("ContentLength")
                blob_modified_at = object_info.get("LastModified")
            filename = os.path.basename(key)
            checksum = metadata.get("sha256_checksum") if metadata else None
            display_name = metadata.get("original_filename", filename) if metadata else filename
            artifact = artifacts_by_uri.get(object_uri)

            sas_urls = await self.async_client.create_sas_urls([object_uri], attachment_filenames=[display_name])
            if not sas_urls:
                continue

            file_infos.append(
                FileInfo(
                    url=sas_urls[0],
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
        container = settings.AZURE_STORAGE_CONTAINER_UPLOADS
        tier = await self._get_storage_tier_for_org(organization_id)
        tags = await self._get_tags_for_org(organization_id)
        # First try uploading with original filename
        try:
            sanitized_filename = os.path.basename(filename)  # Remove any path components
            azure_uri = f"azure://{container}/{settings.ENV}/{organization_id}/{todays_date}/{sanitized_filename}"
            uploaded_uri = await self.async_client.upload_file_stream(azure_uri, fileObj, tier=tier, tags=tags)
        except Exception:
            LOG.error("Failed to upload file to Azure", exc_info=True)
            uploaded_uri = None

        # If upload fails, try again with UUID prefix
        if not uploaded_uri:
            uuid_prefixed_filename = f"{str(uuid.uuid4())}_{filename}"
            azure_uri = f"azure://{container}/{settings.ENV}/{organization_id}/{todays_date}/{uuid_prefixed_filename}"
            fileObj.seek(0)  # Reset file pointer
            uploaded_uri = await self.async_client.upload_file_stream(azure_uri, fileObj, tier=tier, tags=tags)

        if not uploaded_uri:
            LOG.error(
                "Failed to upload file to Azure after retrying with UUID prefix",
                organization_id=organization_id,
                storage_tier=tier,
                filename=filename,
                exc_info=True,
            )
            return None
        LOG.debug(
            "Legacy file upload",
            organization_id=organization_id,
            storage_tier=tier,
            filename=filename,
            uploaded_uri=uploaded_uri,
        )
        # Generate a SAS URL for the uploaded file
        sas_urls = await self.async_client.create_sas_urls([uploaded_uri], attachment_filenames=[None])
        if not sas_urls:
            LOG.error(
                "Failed to create SAS URL for uploaded file",
                organization_id=organization_id,
                storage_tier=tier,
                uploaded_uri=uploaded_uri,
                filename=filename,
                exc_info=True,
            )
            return None
        return sas_urls[0], uploaded_uri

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
        """Build the Azure URI for a browser session file."""
        base = f"azure://{self.container}/v1/{settings.ENV}/{organization_id}/browser_sessions/{browser_session_id}/{artifact_type}"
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
        """Store a file a browser cell downloaded, then register it. Mirrors S3Storage.store_observed_session_download."""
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
        tier = await self._get_storage_tier_for_org(organization_id)
        if isinstance(data, DownloadParts):
            checksum = data.checksum
            await self.async_client.put_parts_if_absent(uri, data.parts, size, checksum, tier)
        else:
            checksum = hashlib.sha256(data).hexdigest()
            await self.async_client.put_file_if_absent(uri, data, checksum, tier)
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
    ) -> str:
        """Sync a file from local browser session to Azure."""
        uri = self._build_browser_session_uri(organization_id, browser_session_id, artifact_type, remote_path, date)
        tier = await self._get_storage_tier_for_org(organization_id)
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
                await self.async_client.upload_file_from_path(uri, upload_file_path, tier=tier, tags=tags)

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
                    await self.async_client.upload_file_from_path(clip_uri, clip_path, tier=tier, tags=tags)
                    return clip_uri

                try:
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

        await self.async_client.upload_file_from_path(uri, local_file_path, tier=tier, tags=tags)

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
        """Delete a file from browser session storage in Azure.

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
                    "Failed to delete browser-session download artifact row; proceeding with Azure delete",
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
        """Check if a file exists in browser session storage in Azure."""
        uri = self._build_browser_session_uri(organization_id, browser_session_id, artifact_type, remote_path, date)
        try:
            info = await self.async_client.get_object_info(uri)
            return info is not None
        except Exception:
            return False

    def assert_managed_file_access(self, uri: str, organization_id: str) -> None:
        try:
            parsed_uri = AzureUri(uri)
        except Exception as e:
            raise PermissionError(f"No permission to access storage URI: {uri}") from e

        # Uploads container: blob paths use {env}/{org}/ or downloads/{env}/{org}/
        if parsed_uri.container == settings.AZURE_STORAGE_CONTAINER_UPLOADS:
            allowed_prefixes = (
                f"{settings.ENV}/{organization_id}/",
                f"{DOWNLOAD_FILE_PREFIX}/{settings.ENV}/{organization_id}/",
            )
            if key_is_org_scoped(parsed_uri.blob_path, allowed_prefixes):
                return

        # Artifacts container: blob paths use v1/{env}/{org}/
        if parsed_uri.container == settings.AZURE_STORAGE_CONTAINER_ARTIFACTS:
            artifact_prefix = f"{self._PATH_VERSION}/{settings.ENV}/{organization_id}/"
            if key_is_org_scoped(parsed_uri.blob_path, (artifact_prefix,)):
                return

        raise PermissionError(f"No permission to access storage URI: {uri}")

    async def download_managed_file(self, uri: str, organization_id: str) -> bytes | None:
        """Download a managed org-scoped file from Azure."""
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
            LOG.warning("Azure managed file head read failed", uri=uri)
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
        urls = await self.async_client.create_sas_urls(
            [uri],
            expiry_seconds=expiry_seconds,
            inline_content_type=inline_content_type,
        )
        return urls[0] if urls else None

    async def file_exists(self, uri: str) -> bool:
        """Check if a file exists at the given Azure URI."""
        try:
            info = await self.async_client.get_object_info(uri)
            return info is not None
        except Exception:
            return False

    @property
    def storage_type(self) -> str:
        """Returns 'azure' as the storage type."""
        return "azure"

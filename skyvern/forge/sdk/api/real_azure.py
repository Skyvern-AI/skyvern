"""Real implementations of Azure clients (Vault and Storage) and their factories."""

import asyncio
import contextlib
import os
import uuid
from collections.abc import AsyncGenerator, Callable
from datetime import datetime, timedelta, timezone
from mimetypes import add_type, guess_type
from pathlib import Path
from typing import IO, Self
from urllib.parse import quote

import structlog
from azure.core import MatchConditions
from azure.core.exceptions import (
    ClientAuthenticationError,
    HttpResponseError,
    ResourceExistsError,
    ResourceModifiedError,
    ResourceNotFoundError,
)
from azure.identity.aio import ClientSecretCredential, DefaultAzureCredential
from azure.keyvault.secrets import KeyVaultSecret
from azure.keyvault.secrets.aio import SecretClient
from azure.storage.blob import BlobBlock, BlobSasPermissions, ContentSettings, StandardBlobTier, generate_blob_sas
from azure.storage.blob.aio import BlobServiceClient, StorageStreamDownloader

from skyvern.config import settings
from skyvern.exceptions import DownloadCopyError
from skyvern.forge.sdk.api.azure import (
    AsyncAzureStorageClient,
    AsyncAzureVaultClient,
    AzureClientFactory,
    AzureUri,
)
from skyvern.forge.sdk.artifact.utils import write_download_copy
from skyvern.forge.sdk.schemas.organizations import AzureClientSecretCredential
from skyvern.utils.content_disposition import build_attachment_disposition

# Register custom mime types for mimetypes guessing
add_type("application/json", ".har")
add_type("text/plain", ".log")
add_type("application/zstd", ".zst")

LOG = structlog.get_logger()

# Each call to the SDK makes up to 4 attempts, so a vault that keeps answering 5xx gets at most 12 per read.
SECRET_READ_MAX_CALLS = 3
SECRET_READ_TIMEOUT_SECONDS = 95.0


class RealAsyncAzureVaultClient(AsyncAzureVaultClient):
    """Real implementation of Azure Vault client using Azure SDK."""

    def __init__(self, credential: ClientSecretCredential | DefaultAzureCredential) -> None:
        self.credential = credential

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc_val: BaseException | None, exc_tb: object
    ) -> None:
        await self.credential.close()

    async def get_secret(self, secret_name: str, vault_name: str) -> str | None:
        secret_client = await self._get_secret_client(vault_name)
        try:
            secret = await self._read_secret(secret_client, secret_name)
            return secret.value
        except ResourceNotFoundError:
            return None
        except Exception:
            LOG.exception("Failed to get secret from Azure Key Vault.", secret_name=secret_name)
            raise
        finally:
            await secret_client.close()

    @staticmethod
    async def _read_secret(secret_client: SecretClient, secret_name: str) -> KeyVaultSecret:
        # The SDK's own retry_status setting would also add attempts on 429, so only a final 5xx repeats the call.
        server_error: HttpResponseError | None = None
        try:
            async with asyncio.timeout(SECRET_READ_TIMEOUT_SECONDS):
                for _ in range(SECRET_READ_MAX_CALLS):
                    try:
                        return await secret_client.get_secret(secret_name)
                    except ClientAuthenticationError:
                        raise
                    except HttpResponseError as exc:
                        if exc.status_code is None or exc.status_code < 500:
                            raise
                        server_error = exc
                        LOG.info(
                            "Azure Key Vault read ended in a server error",
                            secret_name=secret_name,
                            status_code=exc.status_code,
                        )
        except TimeoutError:
            pass
        raise server_error or TimeoutError("Timed out reading the secret from Azure Key Vault")

    @staticmethod
    async def _list_enabled_secret_versions(secret_client: SecretClient, secret_name: str) -> tuple[list[str], bool]:
        previous_versions: list[str] = []
        enumerated_any = False
        try:
            async for properties in secret_client.list_properties_of_secret_versions(secret_name):
                enumerated_any = True
                if properties.enabled is not False and properties.version is not None:
                    previous_versions.append(properties.version)
        except ResourceNotFoundError:
            # A brand-new secret has no version history, so a not-found before any version is
            # enumerated is expected. A not-found after enumeration started means pagination was
            # interrupted, leaving un-enumerated prior versions readable, so the write must fail.
            if enumerated_any:
                raise
            return previous_versions, True
        return previous_versions, False

    async def create_or_update_secret(self, secret_name: str, secret_value: str, vault_name: str) -> str:
        secret_client = await self._get_secret_client(vault_name)
        try:
            previous_versions, secret_missing = await self._list_enabled_secret_versions(secret_client, secret_name)
            if secret_missing:
                try:
                    await secret_client.get_deleted_secret(secret_name)
                except ResourceNotFoundError:
                    pass
                else:
                    LOG.info("Recovering soft-deleted Azure secret before updating it", secret_name=secret_name)
                    await secret_client.recover_deleted_secret(secret_name)
                    previous_versions, _ = await self._list_enabled_secret_versions(secret_client, secret_name)
            secret = await secret_client.set_secret(secret_name, secret_value)
            # Azure Key Vault leaves every prior version enabled and readable by explicit version id; disable
            # the ones that predate this write so a rotated/detached secret value can't be read back.
            for version in previous_versions:
                await secret_client.update_secret_properties(secret_name, version, enabled=False)
            return secret.name
        except Exception:
            LOG.exception("Failed to create secret from Azure Key Vault.", secret_name=secret_name)
            raise
        finally:
            await secret_client.close()

    async def delete_secret(self, secret_name: str, vault_name: str) -> str:
        secret_client = await self._get_secret_client(vault_name)
        try:
            secret = await secret_client.delete_secret(secret_name)
            return secret.name
        except ResourceNotFoundError:
            # An absent secret is already in the state a delete asks for, and a retry could never succeed.
            LOG.info("Azure Key Vault secret already absent; nothing to delete", secret_name=secret_name)
            return secret_name
        except Exception as e:
            LOG.exception("Failed to delete secret from Azure Key Vault.", secret_name=secret_name, error=e)
            raise e
        finally:
            await secret_client.close()

    async def _get_secret_client(self, vault_name: str) -> SecretClient:
        # Azure Key Vault URL format: https://<your-key-vault-name>.vault.azure.net
        # Assuming the secret_name is actually the Key Vault URL and the secret name
        # This needs to be clarified or passed as separate parameters
        # For now, let's assume secret_name is the actual secret name and Key Vault URL is in settings.
        key_vault_url = f"https://{vault_name}.vault.azure.net"  # Placeholder, adjust as needed
        return SecretClient(vault_url=key_vault_url, credential=self.credential)

    async def close(self) -> None:
        await self.credential.close()


class RealAsyncAzureStorageClient(AsyncAzureStorageClient):
    """Async client for Azure Blob Storage operations. Implements AsyncAzureStorageClient protocol."""

    def __init__(
        self,
        account_name: str | None = None,
        account_key: str | None = None,
        token_credential: ClientSecretCredential | None = None,
    ) -> None:
        self.account_name = account_name or settings.AZURE_STORAGE_ACCOUNT_NAME
        self.token_credential = token_credential
        self.account_key = account_key or (None if token_credential else settings.AZURE_STORAGE_ACCOUNT_KEY)

        if not self.account_name or not (self.account_key or self.token_credential):
            raise ValueError("Azure Storage account name and a key or service principal are required")

        self._blob_service_client: BlobServiceClient | None = None
        self._verified_containers: set[str] = set()

    def _get_blob_service_client(self) -> BlobServiceClient:
        if self._blob_service_client is None:
            self._blob_service_client = BlobServiceClient(
                account_url=f"https://{self.account_name}.blob.core.windows.net",
                credential=self.token_credential or self.account_key,
            )
        return self._blob_service_client

    async def _ensure_container_exists(self, container: str) -> None:
        if container in self._verified_containers:
            return
        client = self._get_blob_service_client()
        container_client = client.get_container_client(container)
        try:
            if not await container_client.exists():
                await container_client.create_container()
                LOG.info("Created Azure container", container=container)
        except Exception:
            LOG.debug("Container may already exist", container=container)
        self._verified_containers.add(container)

    async def upload_file(
        self,
        uri: str,
        data: bytes,
        tier: StandardBlobTier = StandardBlobTier.HOT,
        tags: dict[str, str] | None = None,
    ) -> None:
        parsed = AzureUri(uri)
        await self._ensure_container_exists(parsed.container)
        client = self._get_blob_service_client()
        container_client = client.get_container_client(parsed.container)
        await container_client.upload_blob(
            name=parsed.blob_path,
            data=data,
            overwrite=True,
            standard_blob_tier=tier,
            tags=tags,
        )

    async def put_file_if_absent(
        self,
        uri: str,
        data: bytes,
        checksum: str,
        tier: StandardBlobTier = StandardBlobTier.HOT,
    ) -> None:
        """Write a blob only if none exists. An existing blob with the same size and checksum is left alone; a different one raises."""
        parsed = AzureUri(uri)
        await self._ensure_container_exists(parsed.container)
        container_client = self._get_blob_service_client().get_container_client(parsed.container)
        try:
            await container_client.upload_blob(
                name=parsed.blob_path,
                data=data,
                overwrite=False,
                standard_blob_tier=tier,
                metadata={"sha256_checksum": checksum},
            )
        except ResourceExistsError:
            existing = await container_client.get_blob_client(parsed.blob_path).get_blob_properties()
            if existing.size != len(data) or (existing.metadata or {}).get("sha256_checksum") != checksum:
                raise ValueError("existing object differs from the confirmed download") from None

    async def put_parts_if_absent(
        self,
        uri: str,
        parts: AsyncGenerator[bytes],
        size: int,
        checksum: str,
        tier: StandardBlobTier = StandardBlobTier.HOT,
    ) -> None:
        """put_file_if_absent for a blob too large for memory: one part is held at a time.

        Nothing is stored when parts raises: Azure drops blocks that are never committed after a week."""
        parsed = AzureUri(uri)
        await self._ensure_container_exists(parsed.container)
        blob = self._get_blob_service_client().get_container_client(parsed.container).get_blob_client(parsed.blob_path)
        # Uncommitted blocks belong to the path, so two savers of one download need different ids.
        prefix = uuid.uuid4().hex
        blocks: list[BlobBlock] = []
        async with contextlib.aclosing(parts):
            async for part in parts:
                block_id = f"{prefix}{len(blocks):06d}"
                await blob.stage_block(block_id, part, length=len(part), validate_content=True)
                blocks.append(BlobBlock(block_id=block_id))
                # Freed before the next part is asked for, or two would be held.
                del part
        try:
            await blob.commit_block_list(
                blocks,
                metadata={"sha256_checksum": checksum},
                standard_blob_tier=tier,
                match_condition=MatchConditions.IfMissing,
            )
        except Exception as exc:
            # Either the blob was already there, or the answer to a commit that worked was lost.
            try:
                existing = await blob.get_blob_properties()
            except Exception:
                raise exc from None
            if existing.size != size or (existing.metadata or {}).get("sha256_checksum") != checksum:
                raise ValueError("existing object differs from the confirmed download") from None

    async def put_file_if_match(
        self,
        uri: str,
        data: bytes,
        etag: str | None,
        tier: StandardBlobTier = StandardBlobTier.HOT,
        tags: dict[str, str] | None = None,
    ) -> bool:
        """Replace a blob only while it still has ``etag``, or create it only while absent when ``etag`` is None.

        False when the blob changed, appeared or was deleted since it was read."""
        parsed = AzureUri(uri)
        await self._ensure_container_exists(parsed.container)
        container_client = self._get_blob_service_client().get_container_client(parsed.container)
        try:
            if etag:
                await container_client.upload_blob(
                    name=parsed.blob_path,
                    data=data,
                    overwrite=True,
                    etag=etag,
                    match_condition=MatchConditions.IfNotModified,
                    standard_blob_tier=tier,
                    tags=tags,
                )
            else:
                await container_client.upload_blob(
                    name=parsed.blob_path, data=data, overwrite=False, standard_blob_tier=tier, tags=tags
                )
        except (ResourceExistsError, ResourceModifiedError, ResourceNotFoundError):
            return False
        return True

    async def upload_file_from_path(
        self,
        uri: str,
        file_path: str,
        tier: StandardBlobTier = StandardBlobTier.HOT,
        tags: dict[str, str] | None = None,
        metadata: dict[str, str] | None = None,
    ) -> None:
        parsed = AzureUri(uri)
        await self._ensure_container_exists(parsed.container)
        client = self._get_blob_service_client()
        container_client = client.get_container_client(parsed.container)
        content_type, _ = guess_type(file_path)
        content_settings = ContentSettings(content_type=content_type) if content_type else None
        with open(file_path, "rb") as f:
            await container_client.upload_blob(
                name=parsed.blob_path,
                data=f,
                overwrite=True,
                standard_blob_tier=tier,
                tags=tags,
                metadata=metadata,
                content_settings=content_settings,
            )

    async def upload_file_stream(
        self,
        uri: str,
        file_obj: IO[bytes],
        tier: StandardBlobTier = StandardBlobTier.HOT,
        tags: dict[str, str] | None = None,
        metadata: dict[str, str] | None = None,
    ) -> str:
        parsed = AzureUri(uri)
        await self._ensure_container_exists(parsed.container)
        client = self._get_blob_service_client()
        container_client = client.get_container_client(parsed.container)
        await container_client.upload_blob(
            name=parsed.blob_path,
            data=file_obj,
            overwrite=True,
            standard_blob_tier=tier,
            tags=tags,
            metadata=metadata,
        )
        return uri

    async def download_file(
        self,
        uri: str,
        log_exception: bool = True,
        length: int | None = None,
        *,
        raise_on_error: bool = False,
        on_version: Callable[[str], None] | None = None,
    ) -> bytes | None:
        """The whole blob, or only its first ``length`` bytes."""
        parsed = AzureUri(uri)
        try:
            client = self._get_blob_service_client()
            container_client = client.get_container_client(parsed.container)
            blob_client = container_client.get_blob_client(parsed.blob_path)
            if length is None:
                download = await blob_client.download_blob()
            else:
                download = await blob_client.download_blob(offset=0, length=length)
            data = await download.readall()
            if on_version is not None and (etag := download.properties.etag):
                on_version(etag)
            return data
        except ResourceNotFoundError:
            if log_exception:
                LOG.warning("Azure blob not found", uri=uri)
            return None
        except Exception:
            if log_exception:
                LOG.exception("Failed to download from Azure", uri=uri)
            if raise_on_error:
                raise
            return None

    async def download_file_to_path(self, uri: str, path: Path) -> bool:
        """Stream the blob to ``path``; False, after logging, when it cannot be read. A failed local write raises."""
        parsed = AzureUri(uri)
        try:
            container_client = self._get_blob_service_client().get_container_client(parsed.container)
            download = await container_client.get_blob_client(parsed.blob_path).download_blob()
            await write_download_copy(download.chunks(), path, Path(uri).name)
        except DownloadCopyError:
            raise
        except ResourceNotFoundError:
            LOG.warning("Azure blob not found", uri=uri)
            return False
        except Exception:
            LOG.exception("Failed to download from Azure", uri=uri)
            return False
        return True

    async def open_blob_download(self, uri: str, etag: str) -> StorageStreamDownloader[bytes]:
        """A chunked download that fails once the blob is no longer the ``etag`` version."""
        parsed = AzureUri(uri)
        container_client = self._get_blob_service_client().get_container_client(parsed.container)
        blob_client = container_client.get_blob_client(parsed.blob_path)
        return await blob_client.download_blob(etag=etag, match_condition=MatchConditions.IfNotModified)

    async def get_blob_properties(self, uri: str) -> dict | None:
        parsed = AzureUri(uri)
        try:
            client = self._get_blob_service_client()
            container_client = client.get_container_client(parsed.container)
            blob_client = container_client.get_blob_client(parsed.blob_path)
            props = await blob_client.get_blob_properties()
            return {
                "size": props.size,
                "content_type": props.content_settings.content_type if props.content_settings else None,
                "last_modified": props.last_modified,
                "etag": props.etag,
                "metadata": props.metadata,
            }
        except ResourceNotFoundError:
            return None
        except Exception:
            # Propagate transient/authz failures so callers that must distinguish "missing" from
            # "unreadable" (the browser-profile content probe) don't treat a flaky read as not-found and
            # overwrite a saved archive. Graceful callers wrap this via _get_object_info_safe / their own try.
            LOG.exception("Failed to get blob properties", uri=uri)
            raise

    async def blob_exists(self, uri: str) -> bool:
        parsed = AzureUri(uri)
        try:
            client = self._get_blob_service_client()
            container_client = client.get_container_client(parsed.container)
            blob_client = container_client.get_blob_client(parsed.blob_path)
            return await blob_client.exists()
        except Exception:
            return False

    async def delete_blob(self, uri: str) -> None:
        parsed = AzureUri(uri)
        try:
            client = self._get_blob_service_client()
            container_client = client.get_container_client(parsed.container)
            blob_client = container_client.get_blob_client(parsed.blob_path)
            await blob_client.delete_blob()
        except ResourceNotFoundError:
            LOG.debug("Azure blob not found for deletion", uri=uri)
        except Exception:
            LOG.exception("Failed to delete Azure blob", uri=uri)
            raise

    async def list_blobs(self, container: str, prefix: str | None = None) -> list[str]:
        try:
            client = self._get_blob_service_client()
            container_client = client.get_container_client(container)
            blobs = []
            async for blob in container_client.list_blobs(name_starts_with=prefix):
                blobs.append(blob.name)
            return blobs
        except ResourceNotFoundError:
            return []
        except Exception:
            LOG.exception("Failed to list Azure blobs", container=container, prefix=prefix)
            return []

    def create_sas_url(
        self,
        uri: str,
        expiry_seconds: int = 24 * 60 * 60,
        attachment_filename: str | None = None,
        inline_content_type: str | None = None,
    ) -> str | None:
        parsed = AzureUri(uri)
        content_disposition = None
        content_type = None
        if attachment_filename is not None:
            content_disposition = build_attachment_disposition(attachment_filename)
            content_type = "application/octet-stream"
        elif inline_content_type is not None:
            content_disposition = "inline"
            content_type = inline_content_type
        try:
            sas_token = generate_blob_sas(
                account_name=self.account_name,
                container_name=parsed.container,
                blob_name=parsed.blob_path,
                account_key=self.account_key,
                permission=BlobSasPermissions(read=True),
                expiry=datetime.now(timezone.utc) + timedelta(seconds=expiry_seconds),
                content_disposition=content_disposition,
                content_type=content_type,
            )
            blob_path = quote(parsed.blob_path)
            return f"https://{self.account_name}.blob.core.windows.net/{parsed.container}/{blob_path}?{sas_token}"
        except Exception:
            LOG.exception("Failed to create SAS URL", uri=uri)
            return None

    async def create_sas_urls(
        self,
        uris: list[str],
        expiry_seconds: int = 24 * 60 * 60,
        attachment_filenames: list[str | None] | None = None,
        inline_content_type: str | None = None,
    ) -> list[str] | None:
        """With ``attachment_filenames`` (one per uri, None for the blob basename), the URLs force an
        attachment download as octet-stream so stored user content never renders on the storage origin.
        ``inline_content_type`` instead serves every uri inline as that type."""
        if attachment_filenames is not None and len(attachment_filenames) != len(uris):
            raise ValueError("attachment_filenames must have one entry per uri")
        try:
            sas_urls: list[str] = []
            for index, uri in enumerate(uris):
                attachment_filename = None
                if attachment_filenames is not None:
                    attachment_filename = attachment_filenames[index] or os.path.basename(AzureUri(uri).blob_path)
                url = self.create_sas_url(
                    uri,
                    expiry_seconds,
                    attachment_filename=attachment_filename,
                    inline_content_type=inline_content_type,
                )
                if url is None:
                    LOG.warning("SAS URL generation failed, aborting batch", failed_uri=uri, uris=uris)
                    return None
                sas_urls.append(url)
            return sas_urls
        except Exception:
            LOG.exception("Failed to create SAS URLs")
            return None

    async def close(self) -> None:
        try:
            if self._blob_service_client:
                await self._blob_service_client.close()
                self._blob_service_client = None
        finally:
            if self.token_credential:
                await self.token_credential.close()

    async def list_files(self, uri: str) -> list[str]:
        """List files under a URI prefix. Returns blob names relative to container."""
        parsed = AzureUri(uri)
        return await self.list_blobs(parsed.container, parsed.blob_path)

    async def get_object_info(self, uri: str) -> dict | None:
        """Get object info including metadata, last-modified time, and size."""
        props = await self.get_blob_properties(uri)
        if props is None:
            return None
        return {
            "Metadata": props.get("metadata", {}),
            "LastModified": props.get("last_modified"),
            "ContentLength": props.get("size"),
            "ETag": props.get("etag"),
        }

    async def delete_file(self, uri: str) -> None:
        """Delete a file at the given URI."""
        await self.delete_blob(uri)

    async def get_file_metadata(self, uri: str, log_exception: bool = True) -> dict[str, str] | None:
        """Get only the metadata for a file."""
        parsed = AzureUri(uri)
        try:
            client = self._get_blob_service_client()
            container_client = client.get_container_client(parsed.container)
            blob_client = container_client.get_blob_client(parsed.blob_path)
            props = await blob_client.get_blob_properties()
            return props.metadata or {}
        except ResourceNotFoundError:
            if log_exception:
                LOG.warning("Azure blob not found for metadata", uri=uri)
            return None
        except Exception:
            if log_exception:
                LOG.exception("Failed to get blob metadata", uri=uri)
            return None


class RealAzureClientFactory(AzureClientFactory):
    """Factory for creating real Azure Vault and Storage clients."""

    def create_default(self) -> AsyncAzureVaultClient:
        """Create an Azure Vault client using DefaultAzureCredential."""
        return RealAsyncAzureVaultClient(DefaultAzureCredential())

    def create_from_client_secret(self, credential: AzureClientSecretCredential) -> AsyncAzureVaultClient:
        """Create an Azure Vault client using client secret credentials."""
        cred = ClientSecretCredential(
            tenant_id=credential.tenant_id,
            client_id=credential.client_id,
            client_secret=credential.client_secret,
        )
        return RealAsyncAzureVaultClient(cred)

    def create_storage_client(
        self,
        storage_account_name: str,
        storage_account_key: str | None = None,
        service_principal: AzureClientSecretCredential | None = None,
    ) -> AsyncAzureStorageClient:
        """Create an Azure Storage client from an account key or a service principal."""
        if service_principal is not None:
            return RealAsyncAzureStorageClient(
                account_name=storage_account_name,
                token_credential=ClientSecretCredential(
                    tenant_id=service_principal.tenant_id,
                    client_id=service_principal.client_id,
                    client_secret=service_principal.client_secret,
                ),
            )
        return RealAsyncAzureStorageClient(account_name=storage_account_name, account_key=storage_account_key)

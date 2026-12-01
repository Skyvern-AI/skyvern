"""HAR recordings sealed with the artifact file envelope, bound to the task archive that holds them."""

import io
import tempfile
import zipfile
import zlib
from pathlib import Path

import structlog
import zstandard as zstd

from skyvern.config import settings
from skyvern.forge.sdk.artifact.models import Artifact, ArtifactType
from skyvern.forge.sdk.encrypt.files import FILE_MAGIC, decrypt_file, encrypt_file

HAR_ENCRYPTION_PURPOSE = "har"
TASK_ARCHIVE_HAR_MEMBER = "har.har"
_ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
_ZIP_MAGIC = b"PK\x03\x04"

LOG = structlog.get_logger()


def is_sealed(data: bytes) -> bool:
    return data.startswith(FILE_MAGIC)


def _transform(data: bytes, *, organization_id: str, uri: str, seal: bool) -> bytes:
    with tempfile.TemporaryDirectory(prefix="skyvern-har-") as temp_dir:
        source, destination = Path(temp_dir, "in"), Path(temp_dir, "out")
        source.write_bytes(data)
        envelope = encrypt_file if seal else decrypt_file
        envelope(source, destination, organization_id=organization_id, purpose=HAR_ENCRYPTION_PURPOSE, object_id=uri)
        return destination.read_bytes()


def seal_har(data: bytes, *, organization_id: str, uri: str) -> bytes:
    # Ciphertext does not compress, so the HAR is compressed before sealing; HAR JSON never starts with the zstd magic.
    compressed = zstd.ZstdCompressor(level=3).compress(data)
    return _transform(compressed, organization_id=organization_id, uri=uri, seal=True)


def open_har(data: bytes, *, organization_id: str, uri: str) -> bytes:
    if not is_sealed(data):
        return data
    opened = _transform(data, organization_id=organization_id, uri=uri, seal=False)
    return zstd.ZstdDecompressor().decompress(opened) if opened.startswith(_ZSTD_MAGIC) else opened


def open_task_archive(zip_bytes: bytes, *, organization_id: str, uri: str) -> bytes:
    try:
        source = zipfile.ZipFile(io.BytesIO(zip_bytes))
        if TASK_ARCHIVE_HAR_MEMBER not in source.namelist():
            return zip_bytes
        with source.open(TASK_ARCHIVE_HAR_MEMBER) as member_head:
            if not is_sealed(member_head.read(len(FILE_MAGIC))):
                return zip_bytes
    except (zipfile.BadZipFile, zlib.error, RuntimeError, OSError, EOFError):
        # An archive this cannot read holds no HAR we sealed; serve it as stored, as before sealing existed.
        LOG.warning("Task archive is not a readable zip; serving it as stored", uri=uri, exc_info=True)
        return zip_bytes
    with source:
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w") as rebuilt:
            for info in source.infolist():
                data = source.read(info)
                if info.filename == TASK_ARCHIVE_HAR_MEMBER:
                    data = open_har(data, organization_id=organization_id, uri=uri)
                member = zipfile.ZipInfo(info.filename, date_time=info.date_time)
                member.external_attr = info.external_attr
                rebuilt.writestr(member, data, compress_type=info.compress_type)
        return out.getvalue()


def open_retrieved_artifact(artifact: Artifact, data: bytes) -> bytes:
    """Plaintext of a HAR or task archive whose HAR may be sealed; other artifacts pass through."""
    if artifact.artifact_type == ArtifactType.HAR:
        if artifact.bundle_key and data.startswith(_ZIP_MAGIC):
            # Local, GCS and Azure storage return the whole archive for a member read.
            with zipfile.ZipFile(io.BytesIO(data)) as archive:
                data = archive.read(artifact.bundle_key)
        return open_har(data, organization_id=artifact.organization_id, uri=artifact.uri)
    if artifact.artifact_type == ArtifactType.TASK_ARCHIVE and not artifact.bundle_key:
        return open_task_archive(data, organization_id=artifact.organization_id, uri=artifact.uri)
    return data


def may_hold_sealed_har(artifact: Artifact) -> bool:
    # Once HARs have been sealed, keep SKYVERN_ENCRYPT_HAR_FILES on; the PostHog flag is the switch that stops sealing.
    return settings.SKYVERN_ENCRYPT_HAR_FILES and artifact.artifact_type in (
        ArtifactType.HAR,
        ArtifactType.TASK_ARCHIVE,
    )

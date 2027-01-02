from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr


class FileInfo(BaseModel):
    """Information about a downloaded file, including URL and checksum."""

    url: str = Field(..., description="URL to access the file")
    checksum: str | None = Field(None, description="SHA-256 checksum of the file")
    filename: str | None = Field(None, description="Original filename")
    file_size: int | None = Field(None, description="Size of the file in bytes")
    modified_at: datetime | None = Field(None, description="Modified time of the file")
    # Optional: when the FileInfo is built from a DOWNLOAD Artifact row, the
    # row's id is carried through so persisted snapshots (e.g. block outputs)
    # can rebuild fresh signed URLs at API-fetch time even if the snapshot's
    # ``url`` was minted before the artifact-first read existed.
    artifact_id: str | None = Field(None, description="Artifact row id for refresh-on-read")
    # Set on eligible unbundled S3 run downloads from registered rows or listings. Omitted from serialization.
    _s3_object_signature: str | None = PrivateAttr(default=None)


class UploadedFileSignedUrl(BaseModel):
    file_id: str
    signed_url: str
    expires_at: int | None = Field(
        ..., description="Unix seconds after which the URL should not be used; null when it does not expire"
    )
    content_type: str = Field(..., description="The sniffed raster image type")


class FilePage(BaseModel):
    page: int
    width: int
    height: int
    image: str
    # Each word with its left, top, right and bottom in the image.
    words: list[tuple[str, int, int, int, int]]


class FilePages(BaseModel):
    page_count: int
    pages: list[FilePage]


class UploadedFile(BaseModel):
    """A file uploaded through ``POST /v1/upload_file``.

    ``storage_uri`` is the server's own record of where the bytes live and is the only
    value the delete and purge paths dereference; it is never populated from caller input.
    """

    model_config = ConfigDict(from_attributes=True)

    file_id: str
    organization_id: str
    storage_uri: str
    filename: str
    size_bytes: int | None = None
    expires_at: datetime | None = None
    run_id: str | None = None
    deleted_at: datetime | None = None
    created_at: datetime
    modified_at: datetime

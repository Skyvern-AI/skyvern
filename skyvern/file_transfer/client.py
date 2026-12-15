from __future__ import annotations

import hashlib
import tempfile
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, cast

import aiofiles
import grpc

from skyvern.file_transfer.proto import file_transfer_pb2, file_transfer_pb2_grpc
from skyvern.file_transfer.transport import GRPC_OPTIONS, RPC_TRANSFER_OVERHEAD_SECONDS, TRANSFER_CHUNK_BYTES
from skyvern.forge.sdk.services.file_download_utils import publish_unique_download

_file_transfer_pb2 = cast(Any, file_transfer_pb2)
_file_transfer_pb2_grpc = cast(Any, file_transfer_pb2_grpc)


class FileTransferConnectorError(Exception):
    def __init__(self, code: str, bytes_transferred: int = 0):
        self.code = code
        self.bytes_transferred = bytes_transferred
        super().__init__(f"File transfer connector failed ({code})")


def _connection(
    *,
    host: str,
    port: int,
    username: str,
    password: str | None,
    private_key: str | None,
    private_key_passphrase: str | None,
    host_key: str | None,
    connect_timeout: int,
) -> Any:
    return _file_transfer_pb2.Connection(
        host=host,
        port=port,
        username=username,
        password=password or "",
        private_key=private_key or "",
        private_key_passphrase=private_key_passphrase or "",
        host_key=host_key or "",
        connect_timeout_seconds=connect_timeout,
    )


async def _upload_requests(
    file_path: Path,
    *,
    connection: Any,
    remote_path: str | None,
    max_bytes: int,
    timeout_seconds: float,
) -> AsyncIterator[Any]:
    file_size = file_path.stat().st_size
    yield _file_transfer_pb2.UploadRequest(
        start=_file_transfer_pb2.UploadStart(
            connection=connection,
            file_name=file_path.name,
            remote_path=remote_path or "",
            file_size=file_size,
            max_bytes=max_bytes,
            timeout_seconds=timeout_seconds,
        )
    )
    digest = hashlib.sha256()
    chunk_count = 0
    async with aiofiles.open(file_path, "rb") as file:
        while chunk := await file.read(TRANSFER_CHUNK_BYTES):
            digest.update(chunk)
            yield _file_transfer_pb2.UploadRequest(
                chunk=_file_transfer_pb2.TransferChunk(sequence=chunk_count, data=chunk)
            )
            chunk_count += 1
    yield _file_transfer_pb2.UploadRequest(
        end=_file_transfer_pb2.TransferEnd(
            chunk_count=chunk_count,
            total_bytes=file_size,
            sha256=digest.digest(),
        )
    )


async def upload_file_remotely(
    target: str,
    *,
    file_path: str,
    host: str,
    port: int,
    username: str,
    remote_path: str | None,
    password: str | None,
    private_key: str | None,
    private_key_passphrase: str | None,
    host_key: str | None,
    connect_timeout: int,
    max_bytes: int,
    timeout_seconds: float,
) -> str:
    path = Path(file_path)
    if path.stat().st_size > max_bytes:
        raise FileTransferConnectorError("file_too_large")
    channel = grpc.aio.insecure_channel(target, options=GRPC_OPTIONS)
    try:
        stub = _file_transfer_pb2_grpc.FileTransferStub(channel)
        response = await stub.Upload(
            _upload_requests(
                path,
                connection=_connection(
                    host=host,
                    port=port,
                    username=username,
                    password=password,
                    private_key=private_key,
                    private_key_passphrase=private_key_passphrase,
                    host_key=host_key,
                    connect_timeout=connect_timeout,
                ),
                remote_path=remote_path,
                max_bytes=max_bytes,
                timeout_seconds=timeout_seconds,
            ),
            timeout=timeout_seconds + RPC_TRANSFER_OVERHEAD_SECONDS,
        )
        if response.WhichOneof("message") == "error":
            raise FileTransferConnectorError(response.error.code, response.error.bytes_transferred)
        if response.WhichOneof("message") != "result" or not response.result.remote_target:
            raise FileTransferConnectorError("transfer_failed")
        return response.result.remote_target
    except grpc.aio.AioRpcError:
        raise FileTransferConnectorError("unavailable") from None
    finally:
        await channel.close()


async def download_file_remotely(
    target: str,
    *,
    output_dir: str,
    remote_path: str,
    host: str,
    port: int,
    username: str,
    password: str | None,
    private_key: str | None,
    private_key_passphrase: str | None,
    host_key: str | None,
    connect_timeout: int,
    max_bytes: int,
    timeout_seconds: float,
) -> str:
    destination = Path(output_dir)
    destination.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    file_name: str | None = None
    digest = hashlib.sha256()
    expected_sequence = 0
    received = 0
    started = False
    channel = grpc.aio.insecure_channel(target, options=GRPC_OPTIONS)
    try:
        stub = _file_transfer_pb2_grpc.FileTransferStub(channel)
        responses = stub.Download(
            _file_transfer_pb2.DownloadRequest(
                connection=_connection(
                    host=host,
                    port=port,
                    username=username,
                    password=password,
                    private_key=private_key,
                    private_key_passphrase=private_key_passphrase,
                    host_key=host_key,
                    connect_timeout=connect_timeout,
                ),
                remote_path=remote_path,
                max_bytes=max_bytes,
                timeout_seconds=timeout_seconds,
            ),
            timeout=timeout_seconds + RPC_TRANSFER_OVERHEAD_SECONDS,
        )
        output = None
        try:
            async for response in responses:
                message_type = response.WhichOneof("message")
                if message_type == "error":
                    raise FileTransferConnectorError(response.error.code, response.error.bytes_transferred)
                if message_type == "start":
                    if started:
                        raise FileTransferConnectorError("transfer_failed", received)
                    file_name = response.start.file_name
                    if not file_name or file_name in {".", ".."} or Path(file_name).name != file_name:
                        raise FileTransferConnectorError("transfer_failed", received)
                    with tempfile.NamedTemporaryFile(dir=destination, prefix=".sftp-", delete=False) as file:
                        temporary_path = Path(file.name)
                    output = await aiofiles.open(temporary_path, "wb")
                    started = True
                    continue
                if message_type == "chunk":
                    chunk = response.chunk
                    if not started or output is None or chunk.sequence != expected_sequence:
                        raise FileTransferConnectorError("transfer_failed", received)
                    if len(chunk.data) > TRANSFER_CHUNK_BYTES:
                        raise FileTransferConnectorError("transfer_failed", received)
                    received += len(chunk.data)
                    if received > max_bytes:
                        raise FileTransferConnectorError("file_too_large", received)
                    digest.update(chunk.data)
                    await output.write(chunk.data)
                    expected_sequence += 1
                    continue
                if message_type == "end":
                    end = response.end
                    if (
                        not started
                        or output is None
                        or end.chunk_count != expected_sequence
                        or end.total_bytes != received
                        or end.sha256 != digest.digest()
                    ):
                        raise FileTransferConnectorError("transfer_failed", received)
                    await output.close()
                    output = None
                    if temporary_path is None or file_name is None:
                        raise FileTransferConnectorError("transfer_failed", received)
                    return str(publish_unique_download(temporary_path, destination, file_name))
                raise FileTransferConnectorError("transfer_failed", received)
        finally:
            if output is not None:
                await output.close()
        raise FileTransferConnectorError("transfer_failed", received)
    except grpc.aio.AioRpcError:
        raise FileTransferConnectorError("unavailable", received) from None
    finally:
        await channel.close()
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)

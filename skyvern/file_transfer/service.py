from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import logging
import os
import posixpath
import signal
import socket
import tempfile
from collections.abc import AsyncIterator
from contextlib import suppress
from pathlib import Path
from typing import Any, cast

import asyncssh
import grpc

from skyvern.file_transfer.proto import file_transfer_pb2, file_transfer_pb2_grpc
from skyvern.file_transfer.transport import (
    GRPC_OPTIONS,
    MAX_DOWNLOAD_BYTES,
    MAX_TRANSFER_TIMEOUT_SECONDS,
    MAX_UPLOAD_BYTES,
    TRANSFER_CHUNK_BYTES,
)
from skyvern.utils.pinned_transport import is_blocked_ip, normalize_ip

LOG = logging.getLogger(__name__)
_file_transfer_pb2 = cast(Any, file_transfer_pb2)
_file_transfer_pb2_grpc = cast(Any, file_transfer_pb2_grpc)
FileTransferServicerBase: Any = _file_transfer_pb2_grpc.FileTransferServicer
_BLOCKED_HOSTNAMES = frozenset({"localhost", "metadata.google.internal", "kubernetes.default.svc"})
_BLOCKED_SUFFIXES = (".local", ".localhost", ".internal", ".cluster.local", ".svc")


class TransferFailure(Exception):
    def __init__(self, code: str, bytes_transferred: int = 0):
        self.code = code
        self.bytes_transferred = bytes_transferred
        super().__init__(code)


def _bounded(value: float, maximum: float, name: str) -> int | float:
    if value <= 0:
        raise TransferFailure("configuration")
    return min(value, maximum)


def _safe_file_name(name: str) -> str:
    if not name or name in {".", ".."} or Path(name).name != name:
        raise TransferFailure("path_not_found")
    return name


def _normalize_host(host: str) -> str:
    return (host[1:-1] if host.startswith("[") and host.endswith("]") else host).strip().lower().rstrip(".")


def _resolve_public_ips(host: str) -> tuple[str, ...]:
    normalized = _normalize_host(host)
    if not normalized or normalized in _BLOCKED_HOSTNAMES or normalized.endswith(_BLOCKED_SUFFIXES):
        raise TransferFailure("host_blocked")
    try:
        ip = normalize_ip(ipaddress.ip_address(normalized))
    except ValueError:
        ip = None
    if ip is not None:
        # shortcut: managed NetworkPolicy is IPv4-only, add dual-stack policy rules before accepting IPv6 targets.
        if ip.version != 4:
            raise TransferFailure("host_unreachable")
        if is_blocked_ip(ip):
            raise TransferFailure("host_blocked")
        return (str(ip),)
    try:
        infos = socket.getaddrinfo(normalized, None, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        raise TransferFailure("host_unreachable") from None
    resolved: list[str] = []
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        try:
            resolved_ip = normalize_ip(ipaddress.ip_address(sockaddr[0]))
        except ValueError:
            continue
        if resolved_ip.version != 4:
            continue
        if is_blocked_ip(resolved_ip):
            raise TransferFailure("host_blocked")
        value = str(resolved_ip)
        if value not in resolved:
            resolved.append(value)
    if not resolved:
        raise TransferFailure("host_unreachable")
    return tuple(resolved)


async def _connection_kwargs(connection: Any) -> dict[str, Any]:
    host = _normalize_host(connection.host)
    username = connection.username.strip()
    host_key = connection.host_key.strip()
    port = int(connection.port)
    if (
        not host
        or any(character.isspace() for character in host)
        or not username
        or not host_key
        or "\n" in host_key
        or "\r" in host_key
        or not (connection.password or connection.private_key)
    ):
        code = "host_key_missing" if not host_key else "configuration"
        raise TransferFailure(code)
    if port < 1 or port > 65535:
        raise TransferFailure("configuration")
    resolved_ips = await asyncio.to_thread(_resolve_public_ips, host)
    known_host = f"[{host}]:{port}" if port != 22 else host
    kwargs: dict[str, Any] = {
        "host": resolved_ips[0],
        "port": port,
        "username": username,
        "connect_timeout": int(_bounded(connection.connect_timeout_seconds or 30, 30, "connect_timeout_seconds")),
        "host_key_alias": host,
        "known_hosts": f"{known_host} {host_key}\n".encode(),
        "config": None,
        "agent_path": None,
        "gss_host": None,
        "client_keys": None,
    }
    if connection.private_key:
        try:
            kwargs["client_keys"] = [
                asyncssh.import_private_key(
                    connection.private_key,
                    passphrase=connection.private_key_passphrase or None,
                )
            ]
        except (KeyError, ValueError, asyncssh.KeyImportError) as exc:
            raise TransferFailure("configuration") from exc
    if connection.password:
        kwargs["password"] = connection.password
    return kwargs


async def _connect(kwargs: dict[str, Any]) -> Any:
    try:
        return await asyncssh.connect(**kwargs)
    except TimeoutError as exc:
        raise TransferFailure("host_unreachable") from exc


async def _receive_upload(requests: AsyncIterator[Any], start: Any, destination: Path) -> int:
    max_bytes = int(_bounded(start.max_bytes, MAX_UPLOAD_BYTES, "max_bytes"))
    if start.file_size > max_bytes:
        raise TransferFailure("file_too_large")
    digest = hashlib.sha256()
    received = 0
    expected_sequence = 0
    with destination.open("wb") as output:
        async for request in requests:
            message_type = request.WhichOneof("message")
            if message_type == "chunk":
                chunk = request.chunk
                if chunk.sequence != expected_sequence or len(chunk.data) > TRANSFER_CHUNK_BYTES:
                    raise TransferFailure("configuration", received)
                received += len(chunk.data)
                if received > max_bytes:
                    raise TransferFailure("file_too_large", received)
                output.write(chunk.data)
                digest.update(chunk.data)
                expected_sequence += 1
                continue
            if message_type != "end":
                raise TransferFailure("configuration", received)
            end = request.end
            if (
                end.chunk_count != expected_sequence
                or end.total_bytes != received
                or start.file_size != received
                or end.sha256 != digest.digest()
            ):
                raise TransferFailure("transfer_failed", received)
            return received
    raise TransferFailure("transfer_failed", received)


async def _upload(start: Any, local_path: Path) -> str:
    kwargs = await _connection_kwargs(start.connection)
    connection = await _connect(kwargs)
    async with connection, connection.start_sftp_client() as sftp:
        if start.remote_path:
            await sftp.makedirs(start.remote_path, exist_ok=True)
        remote_target = posixpath.join(start.remote_path, start.file_name) if start.remote_path else start.file_name
        await sftp.put(str(local_path), remote_target)
        return remote_target


def _map_failure(exc: Exception, bytes_transferred: int = 0) -> TransferFailure:
    if isinstance(exc, TransferFailure):
        return exc
    if isinstance(exc, asyncssh.PermissionDenied):
        return TransferFailure("authentication_failed", bytes_transferred)
    if isinstance(exc, asyncssh.HostKeyNotVerifiable):
        return TransferFailure("host_key_mismatch", bytes_transferred)
    if isinstance(exc, asyncssh.SFTPNoSuchFile):
        return TransferFailure("path_not_found", bytes_transferred)
    if isinstance(exc, asyncssh.SFTPError):
        return TransferFailure("transfer_failed", bytes_transferred)
    if isinstance(exc, TimeoutError):
        return TransferFailure("transfer_failed", bytes_transferred)
    if isinstance(exc, (OSError, asyncssh.Error)):
        return TransferFailure("host_unreachable", bytes_transferred)
    return TransferFailure("transfer_failed", bytes_transferred)


class FileTransferService(FileTransferServicerBase):
    def __init__(self, scratch_root: Path) -> None:
        self._scratch_root = scratch_root
        self._admission = asyncio.Semaphore(1)

    async def Upload(self, request_iterator: AsyncIterator[Any], context: grpc.aio.ServicerContext) -> Any:
        admitted = False
        bytes_transferred = 0
        try:
            first = await anext(request_iterator)
            if first.WhichOneof("message") != "start":
                raise TransferFailure("configuration")
            start = first.start
            start.file_name = _safe_file_name(start.file_name)
            timeout = float(_bounded(start.timeout_seconds, MAX_TRANSFER_TIMEOUT_SECONDS, "timeout_seconds"))
            async with asyncio.timeout(timeout):
                await self._admission.acquire()
                admitted = True
                with tempfile.TemporaryDirectory(dir=self._scratch_root, prefix="upload-") as temp_dir:
                    local_path = Path(temp_dir) / start.file_name
                    bytes_transferred = await _receive_upload(request_iterator, start, local_path)
                    remote_target = await _upload(start, local_path)
            return _file_transfer_pb2.UploadResponse(
                result=_file_transfer_pb2.UploadResult(remote_target=remote_target)
            )
        except StopAsyncIteration:
            failure = TransferFailure("configuration")
        except Exception as exc:
            failure = _map_failure(exc, bytes_transferred)
            if not isinstance(exc, (TransferFailure, TimeoutError, OSError, asyncssh.Error)):
                LOG.exception("Isolated file transfer failed", extra={"error_type": type(exc).__name__})
        finally:
            if admitted:
                self._admission.release()
        return _file_transfer_pb2.UploadResponse(
            error=_file_transfer_pb2.TransferError(
                code=failure.code,
                bytes_transferred=failure.bytes_transferred,
            )
        )

    async def Download(
        self,
        request: Any,
        context: grpc.aio.ServicerContext,
    ) -> AsyncIterator[Any]:
        admitted = False
        bytes_transferred = 0
        try:
            remote_path = request.remote_path.strip()
            file_name = _safe_file_name(Path(remote_path).name)
            if not remote_path:
                raise TransferFailure("path_not_found")
            max_bytes = int(_bounded(request.max_bytes, MAX_DOWNLOAD_BYTES, "max_bytes"))
            timeout = float(_bounded(request.timeout_seconds, MAX_TRANSFER_TIMEOUT_SECONDS, "timeout_seconds"))
            async with asyncio.timeout(timeout):
                await self._admission.acquire()
                admitted = True
                kwargs = await _connection_kwargs(request.connection)
                connection = await _connect(kwargs)
                async with connection, connection.start_sftp_client() as sftp:
                    attributes = await sftp.stat(remote_path)
                    if attributes.size is not None and attributes.size > max_bytes:
                        raise TransferFailure("file_too_large")
                    yield _file_transfer_pb2.DownloadResponse(
                        start=_file_transfer_pb2.DownloadStart(file_name=file_name)
                    )
                    digest = hashlib.sha256()
                    sequence = 0
                    async with sftp.open(remote_path, "rb") as remote_file:
                        while chunk := await remote_file.read(TRANSFER_CHUNK_BYTES):
                            bytes_transferred += len(chunk)
                            if bytes_transferred > max_bytes:
                                raise TransferFailure("file_too_large", bytes_transferred)
                            digest.update(chunk)
                            yield _file_transfer_pb2.DownloadResponse(
                                chunk=_file_transfer_pb2.TransferChunk(sequence=sequence, data=chunk)
                            )
                            sequence += 1
                    if attributes.size is not None and attributes.size != bytes_transferred:
                        raise TransferFailure("transfer_failed", bytes_transferred)
                    yield _file_transfer_pb2.DownloadResponse(
                        end=_file_transfer_pb2.TransferEnd(
                            chunk_count=sequence,
                            total_bytes=bytes_transferred,
                            sha256=digest.digest(),
                        )
                    )
                    return
        except Exception as exc:
            failure = _map_failure(exc, bytes_transferred)
            if not isinstance(exc, (TransferFailure, TimeoutError, OSError, asyncssh.Error)):
                LOG.exception("Isolated file transfer failed", extra={"error_type": type(exc).__name__})
            yield _file_transfer_pb2.DownloadResponse(
                error=_file_transfer_pb2.TransferError(
                    code=failure.code,
                    bytes_transferred=failure.bytes_transferred,
                )
            )
        finally:
            if admitted:
                self._admission.release()


async def serve() -> None:
    host = os.environ.get("FILE_TRANSFER_GRPC_HOST", "127.0.0.1")
    if host not in {"127.0.0.1", "0.0.0.0"}:
        raise ValueError("FILE_TRANSFER_GRPC_HOST must be 127.0.0.1 or 0.0.0.0")
    port = int(os.environ.get("FILE_TRANSFER_GRPC_PORT", "7821"))
    scratch_root = Path(os.environ.get("FILE_TRANSFER_SCRATCH_DIR", "/tmp/skyvern-file-transfer"))
    scratch_root.mkdir(parents=True, exist_ok=True)

    server = grpc.aio.server(options=GRPC_OPTIONS)
    _file_transfer_pb2_grpc.add_FileTransferServicer_to_server(FileTransferService(scratch_root), server)
    server.add_insecure_port(f"{host}:{port}")
    await server.start()
    LOG.info("Isolated file transfer listening", extra={"host": host, "port": port})
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        with suppress(NotImplementedError):
            loop.add_signal_handler(signum, stop.set)
    await stop.wait()
    await server.stop(MAX_TRANSFER_TIMEOUT_SECONDS)


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    asyncio.run(serve())


if __name__ == "__main__":
    main()

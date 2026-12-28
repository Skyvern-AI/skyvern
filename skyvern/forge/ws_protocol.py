import asyncio
from typing import TYPE_CHECKING, Any, cast

from uvicorn.protocols.websockets.websockets_sansio_impl import WebSocketsSansIOProtocol

from skyvern.forge.ws_flow_control import WRITE_FLOW_CONTROL_SCOPE_KEY

if TYPE_CHECKING:
    from uvicorn._types import ASGISendEvent


class FlowControlledWebSocketsProtocol(WebSocketsSansIOProtocol):
    """Waits for the transport's write buffer to drain after each `websocket.send` on connections whose scope sets
    `WRITE_FLOW_CONTROL_SCOPE_KEY`. Every other connection and message type behaves exactly like the base class."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._buffer_drained = asyncio.Event()
        self._buffer_drained.set()

    def pause_writing(self) -> None:
        self._buffer_drained.clear()

    def resume_writing(self) -> None:
        self._buffer_drained.set()

    def connection_lost(self, exc: Exception | None) -> None:
        self._buffer_drained.set()
        super().connection_lost(exc)

    async def send(self, message: "ASGISendEvent") -> None:
        await super().send(message)
        if message["type"] == "websocket.send" and cast(dict[str, Any], self.scope).get(WRITE_FLOW_CONTROL_SCOPE_KEY):
            try:
                await self._buffer_drained.wait()
            except asyncio.CancelledError:
                # abort() rather than close(): close() first waits for the write buffer to empty.
                self.transport.abort()
                raise

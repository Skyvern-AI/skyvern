import json
from collections.abc import Mapping
from typing import Any

PROTOCOL_VERSION = "2026-07-28"
# JSON-RPC errors about the request itself, so the server ran nothing.
NOT_RUN_CODES = frozenset({-32700, -32600, -32601, -32602, -32020, -32021, -32022, -32042})
ANSWER_MAX_BYTES = 16 * 1024 * 1024


def request_meta(capabilities: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "io.modelcontextprotocol/protocolVersion": PROTOCOL_VERSION,
        "io.modelcontextprotocol/clientInfo": {"name": "Skyvern", "version": "1.0.0"},
        "io.modelcontextprotocol/clientCapabilities": dict(capabilities),
    }


def message_in(text: str, content_type: str) -> dict[str, Any]:
    if "text/event-stream" in content_type.lower():
        # Not splitlines(), which also cuts at characters that a text can hold.
        data = [line.removeprefix("data:") for line in text.split("\n") if line.startswith("data:")]
        text = data[-1] if data else ""
    try:
        message = json.loads(text)
    except (ValueError, RecursionError):
        return {}
    return message if isinstance(message, dict) and "jsonrpc" in message else {}


def quoted(text: str) -> str:
    """A server's words, which a stranger may have chosen, in quotes that they cannot close."""
    line = " ".join(text.split()).replace('"', "'")
    return f'"{line[:500]}{"…" if len(line) > 500 else ""}"'

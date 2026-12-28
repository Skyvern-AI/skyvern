"""Record the model's replies from a real run, and replay them later without a key: the same loop, tools and helper
run against the recorded Messages API replies in order."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx2
from anthropic import AsyncAnthropic


class ReplayExhausted(Exception):
    pass


def stream_events(message: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    """The server-sent events that stream `message`, so a recorded reply can answer a streaming request."""
    usage = dict(message.get("usage") or {})
    start = {key: message.get(key) for key in ("id", "type", "role", "model")}
    events: list[tuple[str, dict[str, Any]]] = [
        (
            "message_start",
            {
                "type": "message_start",
                "message": {**start, "content": [], "stop_reason": None, "stop_sequence": None, "usage": usage},
            },
        )
    ]
    for index, block in enumerate(message.get("content") or []):
        kind = block.get("type")
        if kind == "text":
            opening, deltas = {**block, "text": ""}, [{"type": "text_delta", "text": block.get("text", "")}]
        elif kind == "thinking":
            opening = {**block, "thinking": "", "signature": ""}
            deltas = [
                {"type": "thinking_delta", "thinking": block.get("thinking", "")},
                {"type": "signature_delta", "signature": block.get("signature", "")},
            ]
        elif kind == "tool_use":
            opening = {**block, "input": {}}
            deltas = [{"type": "input_json_delta", "partial_json": json.dumps(block.get("input") or {})}]
        else:
            opening, deltas = block, []
        events.append(
            ("content_block_start", {"type": "content_block_start", "index": index, "content_block": opening})
        )
        events += [("content_block_delta", {"type": "content_block_delta", "index": index, "delta": d}) for d in deltas]
        events.append(("content_block_stop", {"type": "content_block_stop", "index": index}))
    delta = {"stop_reason": message.get("stop_reason"), "stop_sequence": message.get("stop_sequence")}
    events.append(("message_delta", {"type": "message_delta", "delta": delta, "usage": usage}))
    events.append(("message_stop", {"type": "message_stop"}))
    return events


def message_response(message: dict[str, Any], stream: bool) -> httpx2.Response:
    if not stream:
        return httpx2.Response(200, json=message)
    body = "".join(f"event: {name}\ndata: {json.dumps(data)}\n\n" for name, data in stream_events(message))
    return httpx2.Response(200, content=body.encode(), headers={"content-type": "text/event-stream"})


def replay_client(path: str | Path) -> AsyncAnthropic:
    """A client whose Nth request gets the Nth recorded reply. A recorded `{"error": {"status": 529, ...}}` entry is
    answered as that HTTP error, and `{"timeout": true}` as a read timeout."""
    replies: list[dict[str, Any]] = json.loads(Path(path).read_text(encoding="utf-8"))
    served = 0

    def reply(request: httpx2.Request) -> httpx2.Response:
        nonlocal served
        if served >= len(replies):
            raise ReplayExhausted(f"the replay has {len(replies)} replies and the loop asked for more")
        entry = replies[served]
        served += 1
        if entry.get("timeout"):
            raise httpx2.ReadTimeout("replayed timeout", request=request)
        if "error" in entry and "content" not in entry:
            error = entry["error"]
            body = {"type": "error", "error": {"type": error.get("type", "api_error"), "message": error.get("message")}}
            return httpx2.Response(int(error.get("status", 500)), json=body)
        message = {key: value for key, value in entry.items() if key != "timing"}
        return message_response(message, bool(json.loads(request.content or b"{}").get("stream")))

    transport = httpx2.MockTransport(reply)
    return AsyncAnthropic(api_key="replay", max_retries=0, http_client=httpx2.AsyncClient(transport=transport))


class Recorder:
    """Appends each model reply of a real run to a JSON list that replay_client can serve, with its timing and token
    usage under `timing` (replay ignores it)."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.write_text("[]", encoding="utf-8")

    def add(self, entry: dict[str, Any]) -> None:
        replies = json.loads(self.path.read_text(encoding="utf-8"))
        replies.append(entry)
        self.path.write_text(json.dumps(replies, indent=1), encoding="utf-8")

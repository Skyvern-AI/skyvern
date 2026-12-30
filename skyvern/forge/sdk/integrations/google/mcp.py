"""Calls a tool of Google's own MCP servers, through which Google lets an AI agent reach a person's Workspace data:
https://developers.google.com/workspace/guides/configure-mcp-servers"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

import httpx
import structlog

from skyvern.forge.sdk.integrations.google.client import GoogleAPIError, request
from skyvern.forge.sdk.integrations.http import NOT_SENT, ResponseTooLargeError
from skyvern.utils.contained_effects import contained_effect

LOG = structlog.get_logger()

GoogleMCPServer = Literal["calendar", "drive", "gmail", "sheets"]

_PROTOCOL_VERSION = "2026-07-28"
# JSON-RPC errors about the request itself, so Google ran nothing.
_NOT_RUN_CODES = frozenset({-32700, -32600, -32601, -32602, -32020, -32021})
_SAID_MAX_CHARS = 500
# Somebody waits for the answer, so when Google asks for a longer pause they hear that instead.
_MAX_WAIT_SECONDS = 2.0
# Reading a larger answer would hold up everything else this process does.
_ANSWER_MAX_BYTES = 16 * 1024 * 1024


class GoogleMCPError(GoogleAPIError):
    """``message`` is written for the caller. ``outcome_unknown`` says that Google may have made the change."""

    def __init__(self, *, status: int, code: str | None, message: str, outcome_unknown: bool = False) -> None:
        super().__init__(status=status, code=code, message=message)
        self.outcome_unknown = outcome_unknown


class GoogleApprovalNeededError(GoogleMCPError):
    """Google first asks the account's owner whether this call may run. It has not run."""

    def __init__(self, call: str, result: Mapping[str, Any]) -> None:
        asked = ((result.get("inputRequests") or {}).get("approval_choice") or {}).get("params") or {}
        choice = ((asked.get("requestedSchema") or {}).get("properties") or {}).get("approval_choice") or {}
        self.call = call
        self.google_state: str = result.get("requestState") or ""
        self.title: str = choice.get("title") or ""
        self.preview: str = asked.get("message") or ""
        # What Google wants back, and the words for it.
        values = choice.get("enum") or []
        self.choices: dict[str, str] = dict(zip(values, choice.get("enumNames") or values, strict=False))
        # Google puts the question into the title, and repeats it as the message when it has no preview to show.
        parts = " ".join(dict.fromkeys(filter(None, (self.title, self.preview))))
        question = f" Google asks: {_quoted(parts)}" if parts else ""
        super().__init__(
            status=403,
            code="approval_needed",
            message=(
                f"Google wants the owner of this account to approve this first, so it was not carried out.{question}"
            ),
        )


class GoogleAnswerTooLargeError(GoogleMCPError):
    def __init__(self, *, outcome_unknown: bool = False) -> None:
        super().__init__(
            status=413,
            code="answer_too_large",
            message="Google's answer is too large to use. Ask for less at a time.",
            outcome_unknown=outcome_unknown,
        )


@dataclass(frozen=True, slots=True)
class GoogleMCPClient:
    """One account's calls to Google's MCP servers."""

    access_token: str
    before_write: Callable[[], None]
    # What the account's owner chose for a call that Google asked about: the call's key, Google's state, the choice.
    answers: Mapping[str, tuple[str, str]] = field(default_factory=dict)
    # Google takes an answer only for the same arguments, so an action that starts again must not read the clock again.
    started_at: datetime = field(default_factory=lambda: datetime.now(UTC))

    async def read(self, server: GoogleMCPServer, tool: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        return await self._call(server, tool, arguments, write=False)

    async def write(self, server: GoogleMCPServer, tool: str, arguments: Mapping[str, Any]) -> dict[str, Any]:
        """Sent once: Google may have made the change even when its answer was lost."""
        self.before_write()
        return await self._call(server, tool, arguments, write=True)

    async def _call(
        self, server: GoogleMCPServer, tool: str, arguments: Mapping[str, Any], *, write: bool
    ) -> dict[str, Any]:
        started = time.monotonic()
        outcome, reason = "stopped", None
        call = hashlib.sha256(json.dumps([server, tool, arguments], sort_keys=True).encode()).hexdigest()
        try:
            response = await _post(server, tool, arguments, self.access_token, write, self.answers.get(call))
            answer = _answer(response, write, call)
            outcome = "answered"
            return answer
        except GoogleMCPError as error:
            asked = isinstance(error, GoogleApprovalNeededError)
            outcome = "approval_needed" if asked else "unclear" if error.outcome_unknown else "failed"
            reason = error.code or f"http_{error.status}"
            raise
        finally:
            with contained_effect("a call of a Google MCP tool"):
                # Never the arguments or Google's text: both hold names and content.
                LOG.info(
                    "Google MCP tool called",
                    server=server,
                    tool=tool,
                    outcome=outcome,
                    reason=reason,
                    seconds=round(time.monotonic() - started, 2),
                )


# One catalog action done with Google's tools: the action's inputs in, its output out.
MCPAction = Callable[[GoogleMCPClient, Mapping[str, Any]], Awaitable[dict[str, Any]]]


async def _post(
    server: GoogleMCPServer,
    tool: str,
    arguments: Mapping[str, Any],
    access_token: str,
    write: bool,
    owners_answer: tuple[str, str] | None,
) -> httpx.Response:
    params = {
        "name": tool,
        "arguments": dict(arguments),
        "_meta": {
            "io.modelcontextprotocol/protocolVersion": _PROTOCOL_VERSION,
            "io.modelcontextprotocol/clientInfo": {"name": "Skyvern", "version": "1.0.0"},
            # Without this, Google refuses a call that needs approval instead of saying what it asks.
            "io.modelcontextprotocol/clientCapabilities": {"elicitation": {"form": {}}},
        },
    }
    if owners_answer is not None:
        google_state, choice = owners_answer
        params["requestState"] = google_state
        params["inputResponses"] = {"approval_choice": {"action": "accept", "content": {"approval_choice": choice}}}
    try:
        return await request(
            "POST",
            f"https://{server}mcp.googleapis.com/mcp/v1",
            access_token=access_token,
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params},
            headers={
                "Accept": "application/json, text/event-stream",
                "Accept-Language": "en",
                "MCP-Protocol-Version": _PROTOCOL_VERSION,
                # Google's guide leaves these two out, but its servers refuse a call without them.
                "Mcp-Method": "tools/call",
                "Mcp-Name": tool,
            },
            max_attempts=1 if write else 3,
            max_wait_seconds=_MAX_WAIT_SECONDS,
            max_bytes=_ANSWER_MAX_BYTES,
            error_class=GoogleMCPError,
        )
    except ResponseTooLargeError:
        raise GoogleAnswerTooLargeError(outcome_unknown=write) from None
    except GoogleMCPError as lost:
        sent = not isinstance(lost.__cause__, NOT_SENT)
        raise _failure(lost.status, lost.code, "", write and sent) from None


def _message(response: httpx.Response) -> dict[str, Any]:
    """The JSON-RPC message in the reply, which Google sends as JSON or as an event stream. Empty when there is none."""
    text = response.text
    if "text/event-stream" in response.headers.get("content-type", ""):
        # Not splitlines(), which also cuts at characters that a file name can hold.
        data = [line.removeprefix("data:") for line in text.split("\n") if line.startswith("data:")]
        text = data[-1] if data else ""
    try:
        message = json.loads(text)
    except ValueError:
        return {}
    return message if isinstance(message, dict) and "jsonrpc" in message else {}


def _answer(response: httpx.Response, write: bool, call: str) -> dict[str, Any]:
    message = _message(response)
    result = message.get("result") or {}
    if result.get("resultType") == "input_required":
        raise GoogleApprovalNeededError(call, result)
    said = " ".join(item.get("text") or "" for item in result.get("content") or [])
    if response.is_success and result and not result.get("isError"):
        answer = result.get("structuredContent")
        if answer is None:
            try:
                answer = json.loads(said)
            except ValueError:
                pass
        if isinstance(answer, dict):
            return answer
        raise _failure(502, "unreadable_answer", "", write)
    # Google does not send this part with every refusal.
    error = message.get("error") or (result.get("_meta") or {}).get("google.com/error") or {}
    code = error.get("code")
    if not response.is_success:
        status = response.status_code
    elif "error" in message:
        status = 400 if code in _NOT_RUN_CODES else 500
    else:
        status = code if isinstance(code, int) else 500
    reasons = [detail.get("reason") for detail in error.get("details") or []]
    reason = next(filter(None, reasons), None) or error.get("status") or (str(code) if code else None)
    raise _failure(status, reason, said or error.get("message") or "", write)


def _quoted(text: str) -> str:
    """Google's words, which can hold a title that a stranger chose, in quotes that they cannot close."""
    line = " ".join(text.split()).replace('"', "'")
    return f'"{line[:_SAID_MAX_CHARS]}{"…" if len(line) > _SAID_MAX_CHARS else ""}"'


def _failure(status: int, reason: str | None, said: str, write: bool) -> GoogleMCPError:
    refused = 400 <= status < 500 and status != 408
    outcome_unknown = write and not refused
    if status == 429:
        sentence = "Google is limiting requests from AI clients right now. Try again later."
    elif outcome_unknown and said:
        # Google can leave the error code out, also when it only refused.
        unless_clear = "Unless that says that nothing was done, check before you try again."
        sentence = f"Google reported a problem with this change: {_quoted(said)} {unless_clear}"
    elif outcome_unknown:
        sentence = "Google did not confirm this change, so it may have been made. Check before you try again."
    elif said:
        sentence = f"Google did not carry out this request. Google answered: {_quoted(said)}"
    elif refused:
        sentence = f"Google did not carry out this request (HTTP {status})."
    else:
        sentence = "Google could not do this just now. Try again."
    return GoogleMCPError(status=status, code=reason, message=sentence, outcome_unknown=outcome_unknown)

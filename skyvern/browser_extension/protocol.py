from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlsplit

from skyvern.browser_extension.errors import BrowserExtensionError

LEGACY_PROTOCOL_VERSION = 1
PROTOCOL_VERSION = 2
_HANDBACK_MIN_EXTENSION_VERSION = (0, 2, 10)
SUPPORTED_PROTOCOL_VERSIONS = frozenset({LEGACY_PROTOCOL_VERSION, PROTOCOL_VERSION})
EXTENSION_ID = "dhommdmblflboaledbbfkdaapkadphlp"
PAGE_CHANGED_WHILE_RUNNING_MESSAGE = "The page changed while the extension operation was running."
PAGE_CHANGED_BEFORE_START_MESSAGE = "The page changed before the extension operation started."

PAGE_CHANGE_TIER_R_METHODS: frozenset[str] = frozenset(
    {
        "Page.getFrameTree",
        "Page.getLayoutMetrics",
        "Page.captureScreenshot",
        "Network.getResponseBody",
        "Page.enable",
        "Runtime.enable",
        "Log.enable",
        "Network.enable",
        "Page.setLifecycleEventsEnabled",
        "Page.createIsolatedWorld",
        "Target.setAutoAttach",
        "Page.addScriptToEvaluateOnNewDocument",
    }
)
PAGE_CHANGE_TIER_Q_METHODS: frozenset[str] = frozenset(
    {"Runtime.runIfWaitingForDebugger", "Emulation.setFocusEmulationEnabled", "Emulation.setEmulatedMedia"}
)


def supports_handback(version: object) -> bool:
    if not isinstance(version, str):
        return False
    parts = version.split(".")
    try:
        return all(part.isdecimal() for part in parts) and tuple(map(int, parts)) >= _HANDBACK_MIN_EXTENSION_VERSION
    except ValueError:
        return False


def is_tab_close_request(op: str, args: dict) -> bool:
    return op == "tabs.remove" or (op == "debugger.send" and args.get("method") in ("Page.close", "Target.closeTarget"))


def is_page_change_bootstrap(method: str, params: object) -> bool:
    if method != "Runtime.evaluate" or type(params) is not dict or set(params) != {"expression", "contextId"}:
        return False
    context_id = params["contextId"]
    expression = params["expression"]
    if type(context_id) not in (int, float) or context_id < 0 or context_id % 1 != 0 or not isinstance(expression, str):
        return False
    expression = expression.strip()
    if not re.match(r"^\(\(\) => \{\s+const module = \{\};", expression):
        return False
    if re.search(
        r"return new \(module\.exports\.UtilityScript\(\)\)\(globalThis, (?:true|false)\);\s+\}\)\(\);$", expression
    ):
        return True
    injected = re.search(
        r"return new \(module\.exports\.InjectedScript\(\)\)\(globalThis, (\{[^\r\n]*\})\);\s+\}\)\(\);$",
        expression,
    )
    if injected is None:
        return False

    def reject_constant(value: str) -> None:
        raise ValueError(f"Invalid JSON constant: {value}")

    try:
        return isinstance(json.loads(injected[1], parse_constant=reject_constant), dict)
    except (ValueError, RecursionError):
        return False


def is_page_change_exempt(method: str, params: object) -> bool:
    if method == "Input.dispatchKeyEvent":
        return True
    if method == "Input.dispatchMouseEvent":
        if not isinstance(params, dict) or params.get("type") != "mousePressed":
            return True
        count = params.get("clickCount")
        return isinstance(count, (int, float)) and count > 1
    if method == "Page.addScriptToEvaluateOnNewDocument":
        return isinstance(params, dict) and params.get("source") == "" and params.get("runImmediately") is not True
    return (
        method in PAGE_CHANGE_TIER_R_METHODS
        or method in PAGE_CHANGE_TIER_Q_METHODS
        or is_page_change_bootstrap(method, params)
    )


ALLOWED_OPS = frozenset(
    {
        "debugger.attach",
        "debugger.detach",
        "debugger.send",
        "dom.evaluate",
        "dom.fill",
        "tabs.create",
        "tabs.remove",
        "tabs.activate",
        "tabs.list",
    }
)

ALLOWED_EVENTS = frozenset(
    {
        "extension.hello",
        "pairing.approved",
        "debugger.event",
        "debugger.detached",
        "scope.tabAdded",
        "scope.tabRemoved",
        "tabs.created",
    }
)

ERROR_CODES = frozenset(
    {
        "AUTH_FAILED",
        "OP_NOT_ALLOWED",
        "TAB_NOT_FOUND",
        "TAB_NOT_SCOPED",
        "RESTRICTED_URL",
        "ATTACH_FAILED",
        "DEBUGGER_DETACHED",
        "CDP_METHOD_NOT_ALLOWED",
        "CDP_ERROR",
        "COMMAND_TIMEOUT",
        "INTERNAL",
    }
)

ALLOWED_CDP_METHOD_PREFIXES = (
    "Accessibility.",
    "Animation.",
    "CSS.",
    "Console.",
    "DOM.",
    "DOMDebugger.",
    "DOMSnapshot.",
    "DOMStorage.",
    "Debugger.",
    "Emulation.",
    "Fetch.",
    "IO.",
    "Input.",
    "Inspector.",
    "Log.",
    "Network.",
    "Overlay.",
    "Page.",
    "Performance.",
    "Profiler.",
    "Runtime.",
    "Security.",
    "Storage.",
    "Target.",
)

DENIED_CDP_METHODS = frozenset(
    {
        "Network.getAllCookies",
        "Network.clearBrowserCookies",
        "Network.clearBrowserCache",
        "Storage.getCookies",
        "Storage.setCookies",
        "Storage.clearCookies",
    }
)

RESTRICTED_URL_PREFIXES = (
    "chrome://",
    "chrome-untrusted://",
    "chrome-extension://",
    "devtools://",
    "edge://",
    "about:",
    "file://",
)

MessageKind = Literal["response", "event", "pong", "ping", "auth.proof", "extension.reset_ack"]


@dataclass(frozen=True, slots=True)
class ParsedMessage:
    kind: MessageKind
    protocol_version: int
    request_id: str | None = None
    ok: bool | None = None
    result: dict | None = None
    error: dict | None = None
    error_code: str | None = None
    error_message: str | None = None
    event: str | None = None
    params: dict | None = None
    client_nonce: str | None = None
    proof: str | None = None
    reset_epoch: str | None = None
    generation: int | None = None
    failed_tab_count: int | None = None


def build_request(request_id: str, op: str, args: dict, *, protocol_version: int = PROTOCOL_VERSION) -> dict:
    if not isinstance(request_id, str) or not request_id:
        raise BrowserExtensionError("Request id must be a non-empty string")
    if not isinstance(op, str) or op not in ALLOWED_OPS:
        raise BrowserExtensionError(f"Operation is not allowed: {op}")
    if not isinstance(args, dict):
        raise BrowserExtensionError("Request args must be an object")
    if protocol_version not in SUPPORTED_PROTOCOL_VERSIONS:
        raise BrowserExtensionError("Unsupported extension protocol version")
    return {"v": protocol_version, "type": "request", "id": request_id, "op": op, "args": args}


def parse_extension_message(raw: str) -> ParsedMessage:
    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, TypeError) as exc:
        raise BrowserExtensionError("Extension frame is not valid JSON") from exc

    if not isinstance(payload, dict):
        raise BrowserExtensionError("Extension frame must be an object")
    protocol_version = payload.get("v")
    if type(protocol_version) is not int or protocol_version not in SUPPORTED_PROTOCOL_VERSIONS:
        raise BrowserExtensionError("Unsupported extension protocol version")

    frame_type = payload.get("type")
    if frame_type == "response":
        return _parse_response(payload, protocol_version)
    if frame_type == "event":
        return _parse_event(payload, protocol_version)
    if frame_type == "ping":
        return ParsedMessage(kind="ping", protocol_version=protocol_version)
    if frame_type == "pong":
        return ParsedMessage(kind="pong", protocol_version=protocol_version)
    if frame_type == "auth.proof":
        return ParsedMessage(
            kind="auth.proof",
            protocol_version=protocol_version,
            client_nonce=_required_string(payload, "clientNonce"),
            proof=_required_string(payload, "proof"),
        )
    if frame_type == "extension.reset_ack" and protocol_version == PROTOCOL_VERSION:
        reset_epoch = _required_string(payload, "epoch")
        generation = payload.get("generation")
        if type(generation) is not int or generation < 0:
            raise BrowserExtensionError("Extension reset generation must be a non-negative integer")
        ok = payload.get("ok")
        if type(ok) is not bool:
            raise BrowserExtensionError("Extension reset ok must be a boolean")
        failed_tab_count = payload.get("failedTabCount", 0)
        if type(failed_tab_count) is not int or failed_tab_count < 0 or (not ok and failed_tab_count == 0):
            raise BrowserExtensionError("Extension reset failedTabCount must describe failed detachments")
        if ok and failed_tab_count != 0:
            raise BrowserExtensionError("Successful extension reset cannot contain failed detachments")
        return ParsedMessage(
            kind="extension.reset_ack",
            protocol_version=protocol_version,
            reset_epoch=reset_epoch,
            generation=generation,
            ok=ok,
            failed_tab_count=failed_tab_count,
        )
    raise BrowserExtensionError("Unknown extension frame type")


def is_cdp_method_allowed(method: str, params: dict | None = None) -> bool:
    if method in DENIED_CDP_METHODS:
        return False
    if method == "Network.getCookies" and isinstance(params, dict) and "urls" in params:
        return False
    return any(method.startswith(prefix) and len(method) > len(prefix) for prefix in ALLOWED_CDP_METHOD_PREFIXES)


def is_restricted_url(url: str) -> bool:
    normalized_url = url.strip().lower()
    if normalized_url == "about:blank":
        return False
    if normalized_url.startswith(RESTRICTED_URL_PREFIXES):
        return True
    try:
        hostname = urlsplit(normalized_url).hostname
        return hostname is not None and hostname.removesuffix(".") == "chromewebstore.google.com"
    except ValueError:
        return False


def _parse_response(payload: dict, protocol_version: int) -> ParsedMessage:
    request_id = _required_string(payload, "id")
    ok = payload.get("ok")
    if type(ok) is not bool:
        raise BrowserExtensionError("Response ok must be a boolean")

    if ok:
        result = _required_dict(payload, "result")
        return ParsedMessage(
            kind="response", protocol_version=protocol_version, request_id=request_id, ok=True, result=result
        )

    error = _required_dict(payload, "error")
    error_code = _required_string(error, "code")
    error_message = _required_string(error, "message")
    if error_code not in ERROR_CODES:
        raise BrowserExtensionError("Response contains an unknown error code")
    return ParsedMessage(
        kind="response",
        protocol_version=protocol_version,
        request_id=request_id,
        ok=False,
        error=error,
        error_code=error_code,
        error_message=error_message,
    )


def _parse_event(payload: dict, protocol_version: int) -> ParsedMessage:
    event = _required_string(payload, "event")
    if event not in ALLOWED_EVENTS:
        raise BrowserExtensionError("Unknown extension event")
    params = _required_dict(payload, "params")
    if event == "extension.hello":
        reported_version = params.get("protocolVersion")
        if protocol_version == PROTOCOL_VERSION and reported_version != protocol_version:
            raise BrowserExtensionError("Extension hello protocolVersion must match the frame version")
        if reported_version is not None and reported_version != protocol_version:
            raise BrowserExtensionError("Extension hello protocolVersion must match the frame version")
    return ParsedMessage(kind="event", protocol_version=protocol_version, event=event, params=params)


def _required_string(payload: dict, field: str) -> str:
    value = payload.get(field)
    if not isinstance(value, str) or not value:
        raise BrowserExtensionError(f"Extension frame field {field} must be a non-empty string")
    return value


def _required_dict(payload: dict, field: str) -> dict:
    value = payload.get(field)
    if not isinstance(value, dict):
        raise BrowserExtensionError(f"Extension frame field {field} must be an object")
    return value

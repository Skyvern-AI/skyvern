import hashlib
import inspect
import logging
import math
import os
import random
import re
import sys
import threading
import traceback
from collections.abc import Mapping
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
from functools import lru_cache
from itertools import chain
from pathlib import Path
from types import TracebackType
from typing import Any, Callable, Iterator, SupportsIndex, TypeGuard, overload
from urllib.parse import urlsplit, urlunsplit
from weakref import WeakSet

import structlog
from structlog._frames import _find_first_app_frame_and_name
from structlog.typing import EventDict, Processor

from skyvern._version import __version__
from skyvern.config import settings
from skyvern.constants import SCRUBBED_VALUE
from skyvern.forge import app
from skyvern.forge.log_redaction import (
    REDACTED,
    is_proxy_observability_key,
    is_sensitive_key,
    is_url_log_key,
    llm_response_log_metadata,
    redact_bearer_tokens_in_text,
    redact_proxy_observability_value,
    redact_sensitive_fields,
    strip_url_queries_in_printed_object,
    strip_url_queries_in_text,
    strip_url_query,
)
from skyvern.forge.request_privacy import (
    PrivateRequestLogFilter,
    redact_private_foreign_event,
    redact_private_log_event,
)
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.core.organization_age_cache import cached_org_age

LOGGING_LEVEL_MAP: dict[str, int] = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
}

# Resolved once at setup time and injected into every log event.
_entrypoint: str = "unknown"


class _CodeBlockLogRedactionScope:
    __slots__ = ("parent", "platform_ids", "processed_records", "redactor")

    def __init__(
        self,
        redactor: Callable[[Any], Any],
        parent: "_CodeBlockLogRedactionScope | None",
        platform_ids: Mapping[str, str],
    ) -> None:
        self.parent = parent
        self.platform_ids = platform_ids
        self.processed_records: WeakSet[logging.LogRecord] = WeakSet()
        self.redactor: Callable[[Any], Any] | None = redactor


_codeblock_log_scope: ContextVar[_CodeBlockLogRedactionScope | None] = ContextVar(
    "codeblock_log_redaction_scope", default=None
)


@dataclass(frozen=True)
class _LogOrganization:
    organization_id: str
    organization_name: str | None
    org_age: int | None


# Organization fields for the log lines of work that runs outside any SkyvernContext. Deliberately not a
# SkyvernContext: code that branches on having one (run log artifacts, ensure_context) must still see none.
_log_organization: ContextVar[_LogOrganization | None] = ContextVar("log_organization", default=None)


@contextmanager
def log_organization_fields(organization_id: str, organization_name: str | None, org_age: int | None) -> Iterator[None]:
    token = _log_organization.set(_LogOrganization(organization_id, organization_name, org_age))
    try:
        yield
    finally:
        _log_organization.reset(token)


def has_log_organization_fields() -> bool:
    return _log_organization.get() is not None


_STANDARD_LOG_RECORD_FIELDS = frozenset(logging.makeLogRecord({}).__dict__)
_CODEBLOCK_LOG_PAYLOAD_FIELDS = frozenset({"msg", "args", "exc_info", "exc_text", "stack_info"})
# ProcessorFormatter reads these back to rebuild a native structlog event; they carry no caller data.
_STRUCTLOG_RECORD_PLUMBING = frozenset({"_logger", "_name"})
CODEBLOCK_LOG_REDACTED = "[redacted]"
# Logger.callHandlers compares levelno after a handler filter rewrites the record, so a redacted
# numeric attribute is zeroed to keep its type; the level itself is platform-authored and kept.
_CODEBLOCK_LOG_LEVEL_FIELDS = frozenset({"levelno", "levelname"})


def _current_codeblock_log_scope() -> _CodeBlockLogRedactionScope | None:
    scope = _codeblock_log_scope.get()
    while scope is not None:
        if scope.redactor is not None:
            return scope
        scope = scope.parent
    return None


def current_codeblock_log_redactor() -> Callable[[Any], Any] | None:
    scope = _current_codeblock_log_scope()
    return scope.redactor if scope is not None else None


def _install_codeblock_fastmcp_trace_guard() -> None:
    from fastmcp import telemetry as base_telemetry
    from fastmcp.client import telemetry as client_telemetry
    from fastmcp.server import telemetry as server_telemetry
    from mcp.shared import _otel as sdk_telemetry
    from opentelemetry.trace import NoOpTracer

    noop_tracer = NoOpTracer()
    for telemetry in (base_telemetry, client_telemetry, server_telemetry):
        get_tracer = telemetry.get_tracer
        if getattr(get_tracer, "_skyvern_codeblock_guard", False) is True:
            continue

        def guarded_get_tracer(version: str | None = None, *, _get_tracer: Any = get_tracer) -> Any:
            if current_codeblock_log_redactor() is not None:
                return noop_tracer
            return _get_tracer(version)

        guarded_get_tracer._skyvern_codeblock_guard = True  # type: ignore[attr-defined]
        telemetry.get_tracer = guarded_get_tracer

    sdk_tracer = sdk_telemetry._tracer
    if getattr(sdk_tracer, "_skyvern_codeblock_guard", False) is True:
        return

    class GuardedTracer:
        _skyvern_codeblock_guard = True

        def __getattr__(self, name: str) -> Any:
            return getattr(sdk_tracer if current_codeblock_log_redactor() is None else noop_tracer, name)

    sdk_telemetry._tracer = GuardedTracer()  # type: ignore[assignment]


def _render_opaque_log_values(value: Any, redactor: Callable[[Any], Any]) -> Any:
    if type(value) is _GeneratedLogValue:
        # The code-block redactor retains its own policy for these strings.
        return str(value)
    if type(value) is _GeneratedLogInt:
        return int(value)
    if type(value) is _GeneratedLogFloat:
        return float(value)
    if type(value) in (str, int, float, bool, type(None)):
        return value
    if type(value) is dict:
        return {
            _render_opaque_log_values(key, redactor): _render_opaque_log_values(item, redactor)
            for key, item in value.items()
        }
    if type(value) is list:
        return [_render_opaque_log_values(item, redactor) for item in value]
    if type(value) is tuple:
        return tuple(_render_opaque_log_values(item, redactor) for item in value)
    try:
        text = redactor(repr(value))
        # Registered secrets have their own step, but it runs later and cannot find a whole URL without its query.
        scrub = _registered_secret_scrubber()
        return strip_url_queries_in_printed_object(text if scrub is None else scrub(text, 0))
    except BaseException:
        return ""


def _redact_codeblock_log_value(value: Any) -> Any:
    redactor = current_codeblock_log_redactor()
    if redactor is None:
        return value
    try:
        return redactor(_render_opaque_log_values(value, redactor))
    except BaseException:
        return ""


def _is_platform_codeblock_log_value(
    key: object, value: object, platform_ids: Mapping[str, str], context: skyvern_context.SkyvernContext | None
) -> bool:
    if not isinstance(key, str):
        return False
    if type(value) is _GeneratedLogValue and value.field == key:
        return all(generated for _text, generated in value.parts)
    if is_generated_log_field(key, value):
        return True
    if key == "org_age":
        return type(value) is int and context is not None and value == context.org_age
    if key == "logger":
        return _is_module_logger_name(value)
    if key not in _CODEBLOCK_FAIL_CLOSED_ID_KEYS or type(value) is not str or not _PLATFORM_ID_SHAPE.fullmatch(value):
        return False
    return value == platform_ids.get(key) or (context is not None and value == getattr(context, key))


def _is_generated_msg(key: object, value: object) -> bool:
    return type(value) is _GeneratedLogValue and value.field == key and key in ("msg", "structlog_event")


def _redact_codeblock_log_groups(
    groups: tuple[Mapping[Any, Any], ...], untrusted_keys: list[Any]
) -> tuple[list[dict[Any, Any]], dict[Any, str]] | None:
    scope = _current_codeblock_log_scope()
    platform_ids = scope.platform_ids if scope is not None else {}
    context = skyvern_context.current()
    kept = [
        {key for key, value in group.items() if _is_platform_codeblock_log_value(key, value, platform_ids, context)}
        for group in groups
    ]
    values: list[list[Any]] = []
    caller_text: list[str] = []
    for group, kept_keys in zip(groups, kept):
        values.append([])
        for key, value in group.items():
            if key in kept_keys:
                continue
            if _is_generated_msg(key, value):
                caller_text.extend(text for text, generated in value.parts if not generated)
            else:
                values[-1].append(value)
    # Values are redacted positionally so the redactor can never rewrite a trusted field name.
    payload = [*values, untrusted_keys, caller_text]
    redacted = _redact_codeblock_log_value(payload)
    if (
        type(redacted) is not list
        or len(redacted) != len(payload)
        or any(type(items) is not list or len(items) != len(sent) for items, sent in zip(redacted, payload))
        or not all(type(text) is str for text in redacted[-1])
    ):
        return None
    renamed = _renamed_log_keys(untrusted_keys, redacted[-2])
    redacted_text = iter(redacted[-1])
    fields: list[dict[Any, Any]] = []
    for group, kept_keys, redacted_values in zip(groups, kept, redacted):
        remaining = iter(redacted_values)
        fields.append({})
        for key, value in group.items():
            if key in kept_keys:
                fields[-1][key] = value
            elif _is_generated_msg(key, value):
                fields[-1][key] = _GeneratedLogValue(
                    value.field,
                    tuple(
                        (text, True) if generated else (next(redacted_text), False) for text, generated in value.parts
                    ),
                )
            else:
                fields[-1][renamed.get(key, key)] = next(remaining)
    return fields, renamed


def _redact_codeblock_log_record(record: logging.LogRecord) -> bool:
    try:
        message = record.msg if isinstance(record.msg, dict) else record.getMessage()
    except BaseException:
        message = ""
    extras = {
        key: value
        for key, value in record.__dict__.items()
        if key not in _STANDARD_LOG_RECORD_FIELDS and key not in _STRUCTLOG_RECORD_PLUMBING
    }
    metadata: dict[str, str | int | float | bool] = {}
    for key in _STANDARD_LOG_RECORD_FIELDS - _CODEBLOCK_LOG_PAYLOAD_FIELDS:
        value = record.__dict__.get(key)
        if type(value) is str and _is_platform_record_field(key, value):
            continue
        if _is_log_scalar(value):
            metadata[key] = value
        elif value is not None:
            return False
    message_fields = message if isinstance(message, dict) else {"": message}
    redacted = _redact_codeblock_log_groups(
        (message_fields, extras, metadata), _untrusted_log_keys(message_fields, extras)
    )
    if redacted is None:
        return False
    (redacted_message, redacted_extras, redacted_metadata), renamed = redacted
    changed_metadata = {
        key: value if type(value) is str and type(metadata[key]) is str else type(metadata[key])()
        for key, value in redacted_metadata.items()
        if value != metadata[key] and key not in _CODEBLOCK_LOG_LEVEL_FIELDS
    }
    if isinstance(message, dict):
        record.msg = redacted_message
    else:
        record.msg = redacted_message[""] if isinstance(redacted_message[""], str) else ""
    record.__dict__.update(changed_metadata)
    for key in renamed.keys() & extras.keys():
        del record.__dict__[key]
    record.__dict__.update(redacted_extras)
    return True


def _blank_codeblock_log_record(record: logging.LogRecord) -> None:
    record.msg = _blank_codeblock_log_fields(record.msg) if isinstance(record.msg, dict) else CODEBLOCK_LOG_REDACTED
    for key in _STANDARD_LOG_RECORD_FIELDS - _CODEBLOCK_LOG_PAYLOAD_FIELDS:
        value = record.__dict__.get(key)
        if value is not None and key not in _CODEBLOCK_LOG_LEVEL_FIELDS and not _is_platform_record_field(key, value):
            record.__dict__[key] = CODEBLOCK_LOG_REDACTED
    extras = {
        key: value
        for key, value in record.__dict__.items()
        if key not in _STANDARD_LOG_RECORD_FIELDS and key not in _STRUCTLOG_RECORD_PLUMBING
    }
    for key in extras:
        del record.__dict__[key]
    record.__dict__.update(_blank_codeblock_log_fields(extras))


class _CodeBlockParameterLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        scope = _current_codeblock_log_scope()
        if scope is None or record in scope.processed_records:
            return True
        if not _redact_codeblock_log_record(record):
            _blank_codeblock_log_record(record)
        record.args = ()
        record.exc_info = None
        record.exc_text = None
        record.stack_info = None
        scope.processed_records.add(record)
        return True


_CODEBLOCK_PARAMETER_LOG_FILTER = _CodeBlockParameterLogFilter()


@contextmanager
def codeblock_parameter_log_redaction(
    redactor: Callable[[Any], Any], platform_ids: Mapping[str, str]
) -> Iterator[None]:
    parent = _codeblock_log_scope.get()
    parent_scope = _current_codeblock_log_scope()
    parent_redactor = parent_scope.redactor if parent_scope else None
    if parent_redactor is not None:
        nested_redactor = redactor

        def redactor(value: Any) -> Any:
            return nested_redactor(parent_redactor(value))

    scope = _CodeBlockLogRedactionScope(
        redactor, parent, {**(parent_scope.platform_ids if parent_scope else {}), **platform_ids}
    )
    token = _codeblock_log_scope.set(scope)
    try:
        _install_codeblock_fastmcp_trace_guard()
        root_logger = logging.getLogger()
        loggers = [root_logger, logging.getLogger("openai.agents")]
        loggers.extend(
            logger for logger in logging.Logger.manager.loggerDict.values() if isinstance(logger, logging.Logger)
        )
        for logger in loggers:
            for handler in logger.handlers:
                handler.addFilter(_CODEBLOCK_PARAMETER_LOG_FILTER)
        yield
    finally:
        scope.redactor = None
        _codeblock_log_scope.reset(token)


_DRIVER_PIPE_CLOSED_ERROR = "Connection closed while reading from the driver"
_TARGET_CLOSED_ERROR = "Target page, context or browser has been closed"
_ORPHANED_FUTURE_MESSAGE = "Future exception was never retrieved"
_ORPHANED_TASK_MESSAGE = "Task exception was never retrieved"
_TARGET_CLOSED_ERROR_TYPE = "TargetClosedError"
_CHANNEL_COLLECTED_ERROR = "The object has been collected to prevent unbounded heap growth"

# Production collection splits records at the observed 75 KiB boundary. Keep JSON
# below that boundary so one application event remains one Datadog event.
MAX_JSON_LOG_BYTES = 64 * 1024
_OVERSIZED_LOG_VALUE_CHARS = 4 * 1024
_OVERSIZED_LOG_METADATA_CHARS = 512
_OVERSIZED_LOG_FIELDS = (
    "msg",
    "timestamp",
    "level",
    "logger",
    "entrypoint",
    "env",
    "version",
    "event_status",
    "event_severity",
    "event_message",
    "event_host",
    "event_hostname",
    "event_service",
    "event_source",
    "pathname",
    "filename",
    "module",
    "func_name",
    "lineno",
    "request_id",
    "organization_id",
    "organization_name",
    "step_id",
    "task_id",
    "run_id",
    "workflow_id",
    "workflow_run_id",
    "workflow_permanent_id",
    "task_v2_id",
    "browser_session_id",
    "copilot_session_id",
    "browser_container_ip",
    "browser_container_task_arn",
    "error",
    "error_type",
    "error_category",
    "exception_hash",
    "exception",
)


def _json_log_default(obj: Any) -> Any:
    """Serialize what json.dumps cannot, keeping Decimal numeric.

    structlog's fallback is repr(), which renders a Decimal as the string
    "Decimal('0.004')" — valid JSON, but a string facet no query can aggregate.
    A printed locator, frame, or page holds the page's URL, so its query keeps only the key names.
    """
    if isinstance(obj, Decimal):
        return float(obj)
    if hasattr(obj, "__structlog__"):
        return obj.__structlog__()
    return strip_url_queries_in_printed_object(repr(obj))


_JSON_RENDERER = structlog.processors.JSONRenderer(default=_json_log_default)


class _DriverPipeNoiseFilter(logging.Filter):
    """Drop asyncio's orphaned-task/future noise from a torn-down Playwright driver/target.

    All variants are the same benign artifact: a fire-and-forget driver coroutine left a
    task/future behind, then the target/driver went away before it resolved, so asyncio's
    __del__ logs the un-retrieved exception at ERROR. Suppressed cases:
      - driver-pipe close (matched by its distinctive message);
      - patchright's TargetClosedError, matched by exception *type* not text — the same
        "...has been closed" message can also come from a crashed/killed browser, so a
        type check keeps real failures visible (Future variant only, unchanged);
      - Playwright's "Channel.send: The object has been collected ..." teardown, matched by
        its distinctive message on either the Task or Future orphaned-artifact variant.
        This is a recurring, high-volume, pre-existing teardown pattern; it is unrelated to
        OTEL instrumentation (asyncio's __del__ emits it whether or not AsyncioInstrumentor
        is loaded — the instrumentor only adds a trace_coroutine frame to the traceback).
    """

    def filter(self, record: logging.LogRecord) -> bool:
        message = record.getMessage()
        exc = record.exc_info[1] if record.exc_info and len(record.exc_info) > 1 else None
        is_orphaned = _ORPHANED_FUTURE_MESSAGE in message or _ORPHANED_TASK_MESSAGE in message
        if is_orphaned and (
            _CHANNEL_COLLECTED_ERROR in message or (exc is not None and _CHANNEL_COLLECTED_ERROR in str(exc))
        ):
            return False
        if _ORPHANED_FUTURE_MESSAGE not in message:
            return True
        if _DRIVER_PIPE_CLOSED_ERROR in message or (exc is not None and _DRIVER_PIPE_CLOSED_ERROR in str(exc)):
            return False
        if exc is not None:
            return type(exc).__name__ != _TARGET_CLOSED_ERROR_TYPE
        # No exception object to type-check (message-only record) — fall back to the text.
        return _TARGET_CLOSED_ERROR not in message


def _get_entrypoint() -> str:
    """Derive a human-readable entrypoint name for the current process.

    For ``python -m skyvern.forge`` → ``skyvern.forge``
    For ``python scripts/take_screenshot_worker.py`` → ``take_screenshot_worker``
    """
    # For -m invocations, __spec__ gives the clean module name.
    main_mod = sys.modules.get("__main__")
    spec = getattr(main_mod, "__spec__", None) if main_mod else None
    spec_name = getattr(spec, "name", None) if spec else None
    if spec_name and spec_name != "__main__":
        if spec_name.endswith(".__main__"):
            spec_name = spec_name[: -len(".__main__")]
        return spec_name

    # For direct script / uvicorn-reload invocations, use sys.argv[0].
    if sys.argv and sys.argv[0] not in ("-c", "-m"):
        argv0 = Path(sys.argv[0])
        # Handle __main__.py paths (e.g. /path/to/skyvern/forge/__main__.py → skyvern.forge)
        if argv0.name == "__main__.py":
            # Walk up through Python packages (directories with __init__.py)
            parts: list[str] = []
            current = argv0.parent
            while (current / "__init__.py").exists():
                parts.append(current.name)
                current = current.parent
            if parts:
                return ".".join(reversed(parts))
            # Namespace package (no __init__.py) — use the directory name
            return argv0.parent.name
        return argv0.stem

    return "unknown"


def _add_entrypoint(logger: logging.Logger, method_name: str, event_dict: EventDict) -> EventDict:
    """Inject the process entrypoint into every log event (runs for both JSON and console)."""
    event_dict["entrypoint"] = _GeneratedLogValue("entrypoint", ((_entrypoint, True),))
    return event_dict


# Datadog intake preprocessing derives the log's severity/message/host/service/source from
# these reserved attribute names, so a domain kwarg like status="completed" becomes the
# log's severity (`c*` → critical). Renamed at the render seam only: `context.log` (the S3
# run artifact) and the console renderer keep the authored names.
# `severity` is here because it sits between `status` and `level` in Datadog's status-attribute
# list, so stripping only `status` would promote it to the severity source. `msg` is
# deliberately absent: this runs after EventRenamer has moved the real message there, so
# renaming it would strip the message off every line.
RESERVED_LOG_KEY_RENAMES: dict[str, str] = {
    "status": "event_status",
    "severity": "event_severity",
    "message": "event_message",
    "host": "event_host",
    "hostname": "event_hostname",
    "service": "event_service",
    "source": "event_source",
}


def escape_reserved_log_keys(logger: logging.Logger, method_name: str, event_dict: EventDict) -> EventDict:
    for key, renamed in RESERVED_LOG_KEY_RENAMES.items():
        if key in event_dict:
            # setdefault: an explicitly authored `event_*` kwarg wins over the rename.
            event_dict.setdefault(renamed, event_dict.pop(key))
    return event_dict


# Also appended to `msg` so pasting an id (pbs_/wr_/tsk_/...) into Datadog free-text
# search still matches — attribute JSON alone only matches `@field:value` queries.
# Bounded to these short ids on purpose: copying arbitrary kwargs into `msg` is what
# fragmented oversized logs (SKY-13848).
SEARCHABLE_LOG_ID_KEYS: tuple[str, ...] = (
    "request_id",
    "organization_id",
    "organization_name",
    "step_id",
    "task_id",
    "run_id",
    "workflow_id",
    "workflow_run_id",
    "workflow_permanent_id",
    "task_v2_id",
    "browser_session_id",
    "copilot_session_id",
    "browser_container_ip",
    "browser_container_task_arn",
)
_SEARCHABLE_ID_MAX_CHARS = 256
_SEARCHABLE_ID_SHAPE = re.compile(rf"[\w.:/<>+-]{{0,{_SEARCHABLE_ID_MAX_CHARS}}}", re.ASCII)
# A caller-passed ID survives fail-closed only in the "<prefix>_<generate_id()>" shape the database assigns.
_PLATFORM_ID_SHAPE = re.compile(r"[a-z]{1,5}_[0-9]{15,20}", re.ASCII)


def _is_log_scalar(value: object) -> TypeGuard[str | int | float | bool]:
    return type(value) in (str, int, float, bool)


def _is_kept_log_scalar(value: object) -> bool:
    return _is_log_scalar(value) and (type(value) is not str or _is_searchable_id_shape(value))


def _is_searchable_id_shape(value: object) -> bool:
    return type(value) is str and _SEARCHABLE_ID_SHAPE.fullmatch(value) is not None


def _is_fully_generated(key: str, value: "_GeneratedLogValue") -> bool:
    return value.field == key and all(generated for _text, generated in value.parts)


def _is_kept_codeblock_log_field(key: str, value: object) -> bool:
    if key in _CODEBLOCK_FAIL_CLOSED_RESULT_KEYS:
        return _is_platform_codeblock_log_value(key, value, {}, None)
    if isinstance(value, (_GeneratedLogInt, _GeneratedLogFloat)):
        value = _plain_generated_log_value(value)
    if type(value) is _GeneratedLogValue:
        if key in _CODEBLOCK_FAIL_CLOSED_GENERATED_LOG_KEYS:
            return _is_fully_generated(key, value)
        value = str(value)
    if key == "logger":
        return _is_module_logger_name(value)
    if key in _CODEBLOCK_FAIL_CLOSED_ID_KEYS:
        return type(value) is str and _PLATFORM_ID_SHAPE.fullmatch(value) is not None
    return key in _CODEBLOCK_FAIL_CLOSED_KEPT_LOG_KEYS and _is_kept_log_scalar(value)


# Call-site fields come from code objects; logger, thread, process and task names are chosen at runtime.
_CODEBLOCK_CODE_LOCATION_FIELDS = frozenset({"pathname", "filename", "module", "funcName"})


def _is_platform_record_field(key: str, value: object) -> bool:
    if key == "name":
        return _is_module_logger_name(value)
    if type(value) is str:
        return key in _CODEBLOCK_CODE_LOCATION_FIELDS and _is_searchable_id_shape(value)
    return _is_log_scalar(value)


def _is_module_logger_name(value: object) -> bool:
    # Module loggers are named by __name__; any other name may be built at runtime and cannot be checked.
    return value == "root" or (type(value) is str and value in sys.modules)


def _blank_codeblock_log_fields(fields: Mapping[str, Any]) -> dict[str, Any]:
    # An untrusted field name cannot be checked once redaction fails closed, so the field is dropped.
    return {
        key: value if _is_kept_codeblock_log_field(key, value) else CODEBLOCK_LOG_REDACTED
        for key, value in fields.items()
        if key in _CODEBLOCK_TRUSTED_LOG_KEYS
    }


def _untrusted_log_keys(*groups: Mapping[Any, Any]) -> list[Any]:
    return [
        key
        for group in groups
        for key, value in group.items()
        if key not in _CODEBLOCK_TRUSTED_LOG_KEYS and not is_generated_log_field(key, value)
    ]


def _renamed_log_keys(keys: list[Any], redacted_keys: list[Any]) -> dict[Any, str]:
    return {
        key: redacted if type(redacted) is str else CODEBLOCK_LOG_REDACTED
        for key, redacted in zip(keys, redacted_keys)
        if redacted != key
    }


class _ImmutableLogProvenance:
    __slots__ = ()

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("Log provenance is immutable")

    def __delattr__(self, name: str) -> None:
        raise AttributeError("Log provenance is immutable")


class _GeneratedLogValue(str, _ImmutableLogProvenance):
    """Per-event provenance that survives shallow formatter copies and JSON encoding."""

    field: str
    parts: tuple[tuple[str, bool], ...]

    def __new__(cls, field: str, parts: tuple[tuple[str, bool], ...]) -> "_GeneratedLogValue":
        value = super().__new__(cls, "".join(text for text, _generated in parts))
        object.__setattr__(value, "field", field)
        object.__setattr__(value, "parts", parts)
        return value

    def scrub_caller_text(self, scrub: Callable[[str], str]) -> "_GeneratedLogValue":
        return _GeneratedLogValue(
            self.field, tuple((text if generated else scrub(text), generated) for text, generated in self.parts)
        )

    def __reduce__(self) -> tuple[Any, ...]:
        return type(self), (self.field, self.parts)

    def __getitem__(self, key: SupportsIndex | slice) -> str:
        if not isinstance(key, slice) or key.step not in (None, 1):
            return super().__getitem__(key)
        start, stop, _ = key.indices(len(self))
        offset = 0
        parts = []
        for text, generated in self.parts:
            end = offset + len(text)
            if offset < stop and end > start:
                parts.append((text[max(0, start - offset) : stop - offset], generated))
            offset = end
        return _GeneratedLogValue(self.field, tuple(parts))


class _GeneratedLogInt(int, _ImmutableLogProvenance):
    # Stdlib JSON preserves numeric types; other serializers must unwrap provenance first.
    field: str

    def __new__(cls, field: str, value: int) -> "_GeneratedLogInt":
        instance = super().__new__(cls, value)
        object.__setattr__(instance, "field", field)
        return instance

    def __reduce__(self) -> tuple[Any, ...]:
        return type(self), (self.field, int(self))


class _GeneratedLogFloat(float, _ImmutableLogProvenance):
    field: str

    def __new__(cls, field: str, value: float) -> "_GeneratedLogFloat":
        instance = super().__new__(cls, value)
        object.__setattr__(instance, "field", field)
        return instance

    def __reduce__(self) -> tuple[Any, ...]:
        return type(self), (self.field, float(self))


@overload
def _generated_log_value(field: str, value: str) -> str: ...


@overload
def _generated_log_value(field: str, value: int) -> int: ...


@overload
def _generated_log_value(field: str, value: float) -> float: ...


@overload
def _generated_log_value(field: str, value: None) -> None: ...


def _generated_log_value(field: str, value: str | int | float | None) -> str | int | float | None:
    """Only mark independently generated values; their contents deliberately bypass matching."""
    if isinstance(value, str):
        return _GeneratedLogValue(field, ((value, True),))
    if isinstance(value, int) and not isinstance(value, bool):
        return _GeneratedLogInt(field, value)
    if isinstance(value, float):
        return _GeneratedLogFloat(field, value)
    return value


@overload
def _model_log_value(field: str, value: str) -> str: ...


@overload
def _model_log_value(field: str, value: None) -> None: ...


def _model_log_value(field: str, value: str | None) -> str | None:
    if type(value) is _GeneratedLogValue and _is_fully_generated("model_name", value):
        return _generated_log_value(field, value)
    return str(value) if value is not None else None


def is_generated_log_field(key: object, value: object) -> bool:
    return (
        isinstance(value, (_GeneratedLogValue, _GeneratedLogInt, _GeneratedLogFloat))
        and type(value) in (_GeneratedLogValue, _GeneratedLogInt, _GeneratedLogFloat)
        and value.field == key
    )


def _plain_generated_log_value(value: Any) -> Any:
    if type(value) is _GeneratedLogValue:
        return str(value)
    if type(value) is _GeneratedLogInt:
        return int(value)
    if type(value) is _GeneratedLogFloat:
        return float(value)
    return value


class _LogTimeStamper(structlog.processors.TimeStamper):
    def __call__(self, logger: logging.Logger, method_name: str, event_dict: EventDict) -> EventDict:
        event_dict = super().__call__(logger, method_name, event_dict)
        event_dict[self.key] = _GeneratedLogValue(self.key, ((event_dict[self.key], True),))
        return event_dict


class _LogCallsiteParameterAdder(structlog.processors.CallsiteParameterAdder):
    def __init__(self, parameters: set[structlog.processors.CallsiteParameter]) -> None:
        # Without the ignore, this override is the first non-structlog frame and becomes the reported call site.
        super().__init__(parameters, additional_ignores=[__name__])
        self._keys = tuple(parameter.value for parameter in parameters)

    def __call__(self, logger: logging.Logger, method_name: str, event_dict: EventDict) -> EventDict:
        # structlog's getframeinfo(frame) reads the caller's source for context lines no field uses, and its first
        # call maps every loaded module to its file (~0.2 s of worker boot); context=0 skips the read. The private
        # structlog names below hold only under the structlog<24 pin, and this adder never sees stdlib records.
        frame, module = _find_first_app_frame_and_name(additional_ignores=self._additional_ignores)
        frame_info = inspect.getframeinfo(frame, context=0)
        for parameter, handler in self._active_handlers:
            event_dict[parameter.value] = handler(module, frame_info)
        for key in self._keys:
            if type(event_dict.get(key)) in (str, int):
                event_dict[key] = _generated_log_value(key, event_dict[key])
        return event_dict


def _add_log_level(logger: logging.Logger, method_name: str, event_dict: EventDict) -> EventDict:
    event_dict = structlog.stdlib.add_log_level(logger, method_name, event_dict)
    event_dict["level"] = _GeneratedLogValue("level", ((event_dict["level"], True),))
    return event_dict


# These context fields come from authenticated/persisted entities: org_auth_service,
# workflow/service, agent.execute_step, and script_service's task/step creation.
# run_id carries a parent execution identity. request_id originates in API middleware.
# Context membership alone is insufficient: organization_name, Copilot chat_id,
# browser_session_id, and browser routing values can come from caller input.
_GENERATED_CONTEXT_ID_KEYS = frozenset(
    {
        "request_id",
        "organization_id",
        "step_id",
        "task_id",
        "run_id",
        "workflow_id",
        "workflow_run_id",
        "workflow_permanent_id",
        "task_v2_id",
    }
)
_CODEBLOCK_FAIL_CLOSED_KEPT_LOG_KEYS = frozenset(
    {
        *_GENERATED_CONTEXT_ID_KEYS,
        "workflow_run_block_id",
        "level",
        "timestamp",
        "logger",
        "env",
        "version",
        "pathname",
        "filename",
        "module",
        "func_name",
        "lineno",
    }
)
# Fail-closed keeps a generated value in these keys only if every part is generated; a generated value in any
# other key is judged as its plain string.
_CODEBLOCK_FAIL_CLOSED_GENERATED_LOG_KEYS = frozenset({"timestamp", *SEARCHABLE_LOG_ID_KEYS, "file"})
_CODEBLOCK_FAIL_CLOSED_ID_KEYS = _GENERATED_CONTEXT_ID_KEYS | {"workflow_run_block_id"}
# How a run ended: a code and an exception class from fixed lists, and two counts. Only the worker marks them as
# generated; any other value is blanked.
_CODEBLOCK_FAIL_CLOSED_RESULT_KEYS = frozenset(
    {
        "runner_error_code",
        "runner_exception_class",
        "runner_page_operation_count",
        "runner_billable_page_operation_count",
    }
)
# Field names the platform writes; any other name may be built from caller data and is redacted like a value.
_CODEBLOCK_TRUSTED_LOG_KEYS = (
    _CODEBLOCK_FAIL_CLOSED_KEPT_LOG_KEYS
    | _CODEBLOCK_FAIL_CLOSED_GENERATED_LOG_KEYS
    | _CODEBLOCK_FAIL_CLOSED_RESULT_KEYS
    | {"", "event", "msg"}
)
_GENERATED_CONTEXT_LOG_KEYS = _GENERATED_CONTEXT_ID_KEYS | {"codeblock_execution_path"}


def add_log_context(logger: logging.Logger, method_name: str, event_dict: EventDict) -> EventDict:
    """Add request and process context, appending only the correlation ids to ``msg``."""
    context_fields: EventDict = {key: event_dict[key] for key in SEARCHABLE_LOG_ID_KEYS if key in event_dict}
    context_fields.update(
        env=_GeneratedLogValue("env", ((settings.ENV, True),)),
        version=_GeneratedLogValue("version", ((__version__, True),)),
    )
    context = skyvern_context.current()
    if context:
        for key in (*SEARCHABLE_LOG_ID_KEYS, "codeblock_execution_path"):
            value = getattr(context, key, None)
            if value:
                context_fields[key] = (
                    _GeneratedLogValue(key, ((value, True),))
                    if key in _GENERATED_CONTEXT_LOG_KEYS and type(value) is str
                    else value
                )
        # An org created today is 0 days old, so presence is tested against None, not truthiness.
        if context.org_age is not None:
            context_fields["org_age"] = _generated_log_value("org_age", context.org_age)
    elif (log_organization := _log_organization.get()) is not None:
        context_fields["organization_id"] = _GeneratedLogValue(
            "organization_id", ((log_organization.organization_id, True),)
        )
        if log_organization.organization_name:
            context_fields["organization_name"] = log_organization.organization_name
        if log_organization.org_age is not None:
            context_fields["org_age"] = _generated_log_value("org_age", log_organization.org_age)
    # Lines that only name an organization take its age from the process cache; a miss adds no field.
    organization_id = context_fields.get("organization_id")
    if "org_age" not in context_fields and isinstance(organization_id, str):
        org_age = cached_org_age(organization_id)
        if org_age is not None:
            context_fields["org_age"] = _generated_log_value("org_age", org_age)
    # Scrub complete caller values before slicing the searchable suffix. Replace
    # their original keys too: masking can change a key's spelling.
    event_dict = {key: value for key, value in event_dict.items() if key not in context_fields}
    event_dict.update(redact_registered_secrets(logger, method_name, context_fields))

    scope = _current_codeblock_log_scope()
    platform_ids = scope.platform_ids if scope is not None else {}
    searchable_ids: list[tuple[str, bool]] = []
    for key in SEARCHABLE_LOG_ID_KEYS:
        value = event_dict.get(key)
        if isinstance(value, str) and value:
            generated = (type(value) is _GeneratedLogValue and value.field == key) or value == platform_ids.get(key)
            searchable_ids.append((f"{key}={value[:_SEARCHABLE_ID_MAX_CHARS]}", generated))
    msg = event_dict.get("msg")
    if searchable_ids and isinstance(msg, str):
        parts = [(str(msg), False), (" | ", True)]
        for index, part in enumerate(searchable_ids):
            if index:
                parts.append((", ", True))
            parts.append(part)
        event_dict["msg"] = _GeneratedLogValue("msg", tuple(parts))

    return event_dict


def _truncate_log_value(value: Any, max_chars: int) -> Any:
    if value is None or isinstance(value, (bool, float)):
        return value
    if isinstance(value, int):
        value = int(value)
    text = value if isinstance(value, str) else str(value)
    if isinstance(value, int) and len(text) <= max_chars:
        return value
    if len(text) <= max_chars:
        return text
    return f"{text[:max_chars]}... [truncated]"


# Server-authored internal envelopes: kept on the stdout/Datadog record but popped before the
# downloadable context.log artifact, and preserved (keys not scrubbed) by the secret scrubber.
INTERNAL_ATTRIBUTION_ENVELOPE_KEYS: tuple[str, ...] = ("failure_attribution", "operation_attribution")


def _bounded_failure_attribution(logger: logging.Logger, method_name: str, event_dict: EventDict) -> EventDict:
    bounded: EventDict = {}
    for key in INTERNAL_ATTRIBUTION_ENVELOPE_KEYS:
        attribution = event_dict.get(key)
        if isinstance(attribution, dict) and len(_JSON_RENDERER(logger, method_name, attribution)) <= 1024:
            bounded[key] = attribution
    return bounded


def render_bounded_json(logger: logging.Logger, method_name: str, event_dict: EventDict) -> str:
    """Render one valid JSON record below the collector's observed split boundary."""
    rendered = _JSON_RENDERER(logger, method_name, event_dict)
    # JSONRenderer's default serializer escapes non-ASCII characters, so character
    # length is also the emitted UTF-8 byte length without allocating another copy.
    original_size_bytes = len(rendered)
    if original_size_bytes <= MAX_JSON_LOG_BYTES:
        return rendered

    bounded = {
        key: _truncate_log_value(
            event_dict[key],
            _OVERSIZED_LOG_VALUE_CHARS if key in {"msg", "exception"} else _OVERSIZED_LOG_METADATA_CHARS,
        )
        for key in _OVERSIZED_LOG_FIELDS
        if key in event_dict
    }
    bounded_attribution = _bounded_failure_attribution(logger, method_name, event_dict)
    bounded.update(bounded_attribution)
    omitted_fields = sorted(str(key)[:128] for key in event_dict if key not in bounded)
    bounded.update(
        {
            "log_truncated": True,
            "original_size_bytes": original_size_bytes,
            "omitted_field_count": len(omitted_fields),
            "omitted_fields": omitted_fields[:50],
        }
    )
    rendered = _JSON_RENDERER(logger, method_name, bounded)
    if len(rendered) <= MAX_JSON_LOG_BYTES:
        return rendered

    # Unusual escaped/control-heavy metadata can expand during JSON encoding. Keep a
    # minimal correlated record rather than emitting another line the collector splits.
    minimal = {
        key: _truncate_log_value(bounded[key], 256 if key == "msg" else 128)
        for key in _OVERSIZED_LOG_FIELDS
        if key in bounded and key != "exception"
    }
    minimal.update(bounded_attribution)
    minimal.update(
        {
            "log_truncated": True,
            "original_size_bytes": original_size_bytes,
            "omitted_field_count": sum(1 for key in event_dict if key not in minimal),
        }
    )
    rendered = _JSON_RENDERER(logger, method_name, minimal)
    if len(rendered) <= MAX_JSON_LOG_BYTES:
        return rendered
    return _JSON_RENDERER(
        logger,
        method_name,
        {
            "msg": "Oversized log record",
            "level": _truncate_log_value(event_dict.get("level"), 32),
            "log_truncated": True,
            "original_size_bytes": original_size_bytes,
            "omitted_field_count": len(event_dict),
        },
    )


def _number_log_forms(node: int | float | Decimal) -> set[str]:
    # The JSON renderer emits a Decimal as a float, and an integral float reads as its int too.
    forms = {str(node)}
    try:
        as_float = float(node)
        forms.add(str(as_float))
        if math.isfinite(as_float) and as_float.is_integer():
            forms.add(str(int(node)))
    except (OverflowError, ValueError):
        pass
    return forms


# Another session's short value is chance inside an id, path, date or decimal, so it matches only a whole token:
# a letter, digit or "_" joins, as does ".", ":" or "-" beside a digit, but a %XX, \n, \r, \t or \uXXXX escape separates.
_TOKEN_LEFT = r"(?:(?<![A-Za-z0-9_])(?<![0-9][.:-])|(?<=%[0-9A-Fa-f]{2})|(?<=\\[nrt])|(?<=\\u[0-9A-Fa-f]{4}))"
_TOKEN_RIGHT = r"(?![A-Za-z0-9_])(?![.:-][0-9])"
_SHORT_TOKEN = re.compile(rf"{_TOKEN_LEFT}[A-Za-z0-9]{{1,3}}{_TOKEN_RIGHT}")
_SHORT_TOKEN_VALUE = re.compile(r"[A-Za-z0-9]{1,3}")


def _is_token_char(char: str) -> bool:
    return char.isascii() and char.isalnum()


@lru_cache(maxsize=1)
def _short_value_scrubber(values: frozenset[str], placeholder: str) -> Callable[[str], str] | None:
    if not values:
        return None
    tokens = frozenset(value for value in values if _SHORT_TOKEN_VALUE.fullmatch(value))
    others = sorted(values - tokens, key=len, reverse=True)
    # A value with punctuation, such as "#7", gets a boundary only on an alphanumeric edge, so "x#7" still matches.
    edged = (
        re.compile(
            "|".join(
                (_TOKEN_LEFT if _is_token_char(value[0]) else "")
                + re.escape(value)
                + (_TOKEN_RIGHT if _is_token_char(value[-1]) else "")
                for value in others
            )
        )
        if others
        else None
    )

    def scrub(text: str) -> str:
        if tokens:
            text = _SHORT_TOKEN.sub(lambda match: placeholder if match.group() in tokens else match.group(), text)
        return text if edged is None else edged.sub(placeholder, text)

    return scrub


# The fallback below cannot import, because this processor also runs while the interpreter is tearing
# down and `sys.meta_path` is gone. Mirrors secret_scrub.REDACTED_SECRET_PLACEHOLDER, which a test pins.
_FALLBACK_REDACTED_SECRET_PLACEHOLDER = "[REDACTED_SECRET]"
_SecretScrubSymbols = tuple[
    str,
    Callable[[str], list[str]],
    Callable[[], tuple[list[str], frozenset[str]]],
    Callable[[frozenset[str]], Callable[[str], str] | None],
    Callable[[frozenset[str]], frozenset[str]],
]
_secret_scrub_symbols_cache: _SecretScrubSymbols | None = None


def _secret_scrub_symbols() -> _SecretScrubSymbols:
    """Resolve the scrub registry's holder and helpers once, then serve them from this cache.

    Logging starts before the application exists, so the import stays deferred; it never initializes
    the app or logs from a processor. Caching it keeps a record emitted during interpreter exit — when
    no import can succeed — on the same scrubbing path as every other record.
    """
    global _secret_scrub_symbols_cache  # noqa: PLW0603
    if _secret_scrub_symbols_cache is None:
        from skyvern.utils.redacted_input_values import redacted_value_text_scrubber
        from skyvern.utils.redacted_value_parts import with_value_parts
        from skyvern.utils.secret_scrub import REDACTED_SECRET_PLACEHOLDER, encoded_secret_variants, log_scrub_values

        _secret_scrub_symbols_cache = (
            REDACTED_SECRET_PLACEHOLDER,
            encoded_secret_variants,
            log_scrub_values,
            redacted_value_text_scrubber,
            with_value_parts,
        )
    return _secret_scrub_symbols_cache


def _registered_secret_scrubber(
    *, logging_envelope: bool = False, protocol_level: str | None = None
) -> Callable[[Any, int], Any] | None:
    placeholder, encoded_secret_variants, log_scrub_values, redacted_value_text_scrubber, with_value_parts = (
        _secret_scrub_symbols()
    )
    redacted_scrub: Callable[[str], str] | None = None
    ember_values, short_values = log_scrub_values()
    ember_variants = set(ember_values)
    # The line's own values are already replaced as text by then, so this pass needs no exclusion for them.
    short_scrub = _short_value_scrubber(short_values, placeholder)
    registered: set[str] = set()
    context = skyvern_context.current()
    if context is not None:
        registered.update(getattr(context, "runtime_secret_values", ()))
        workflow_run_id = getattr(context, "workflow_run_id", None)
        if workflow_run_id:
            from skyvern.forge import app

            manager = None
            try:
                manager = app.WORKFLOW_CONTEXT_MANAGER
            except (AttributeError, RuntimeError):
                pass
            if manager is not None:
                registered.update(
                    manager.get_secret_values_for_run(workflow_run_id, respect_artifact_redaction_flag=False)
                )
                run_context = manager.redaction_inputs_for_run(workflow_run_id)
                if run_context is not None:
                    # Artifact collection filters short credentials. Diagnostic
                    # logs must protect every nonempty registered string instead.
                    registered.update(
                        value for value in run_context.secrets.values() if isinstance(value, str) and value
                    )
                    redacted_scrub = redacted_value_text_scrubber(with_value_parts(run_context.redacted_values))
    run_variants: set[str] = set()
    for value in registered:
        if isinstance(value, str) and value:
            run_variants.update(encoded_secret_variants(value))
    if not ember_variants and not run_variants and short_scrub is None and redacted_scrub is None:
        return None
    secrets = sorted(ember_variants | run_variants, key=len, reverse=True)
    seen: set[int] = set()
    remaining = 10_000

    def scrub(node: Any, depth: int = 0, *, preserve_keys: bool = False, is_key: bool = False) -> Any:
        nonlocal remaining
        remaining -= 1
        if remaining < 0:
            raise ValueError("Log redaction node limit exceeded")
        if depth > 20:
            return placeholder
        if isinstance(node, str):
            for secret in secrets:
                node = node.replace(secret, placeholder)
            if short_scrub is not None:
                node = short_scrub(node)
            # A redacted input matches loosely, so a field name is left alone: a common word would rename it.
            return node if redacted_scrub is None or is_key else redacted_scrub(node)
        if node is None or isinstance(node, bool):
            return node
        if isinstance(node, (int, float, Decimal)):
            # A Copilot value replaces only a number that is the value, since a short one among a duration's
            # digits is chance. The run's own secrets replace any number that contains them.
            forms = _number_log_forms(node)
            if not forms.isdisjoint(ember_variants) or any(secret in form for form in forms for secret in run_variants):
                return placeholder
            if redacted_scrub is not None and any(redacted_scrub(form) == placeholder for form in forms):
                return placeholder
            return node

        marker = id(node)
        if marker in seen:
            return placeholder
        seen.add(marker)
        if isinstance(node, Mapping):
            result = {}
            for key, item in node.items():
                # Root envelope keys must stay recognizable to renderers and the artifact processor.
                # Attribution is server-authored, so its nested mapping keys are structural too.
                protocol_field = (
                    logging_envelope
                    and depth == 0
                    and type(key) is str
                    and key in ("event", "msg", "level", *INTERNAL_ATTRIBUTION_ENVELOPE_KEYS)
                )
                generated_field = depth == 0 and is_generated_log_field(key, item)
                output_key = (
                    key if preserve_keys or protocol_field or generated_field else scrub(key, depth + 1, is_key=True)
                )
                if generated_field:
                    result[output_key] = (
                        item.scrub_caller_text(lambda text: scrub(text, depth + 1))
                        if type(item) is _GeneratedLogValue
                        else item
                    )
                elif protocol_field and key == "level" and type(item) is str and item == protocol_level:
                    result[output_key] = protocol_level
                else:
                    result[output_key] = scrub(
                        item,
                        depth + 1,
                        preserve_keys=preserve_keys or (protocol_field and key in INTERNAL_ATTRIBUTION_ENVELOPE_KEYS),
                    )
            return result
        if isinstance(node, list):
            return [scrub(item, depth + 1, preserve_keys=preserve_keys) for item in node]
        if isinstance(node, tuple):
            return tuple(scrub(item, depth + 1, preserve_keys=preserve_keys) for item in node)
        if isinstance(node, (set, frozenset)):
            return type(node)(scrub(item, depth + 1, preserve_keys=preserve_keys) for item in node)
        # Freeze opaque renderable values before context teardown. Calling the
        # renderer later could expose a secret through repr or __structlog__.
        if hasattr(node, "__structlog__"):
            return scrub(node.__structlog__(), depth + 1, preserve_keys=preserve_keys)
        # A secret can be a whole URL, so its query is cut only after the scrub.
        return strip_url_queries_in_printed_object(scrub(repr(node), depth + 1))

    return scrub


def redact_registered_log_payload(body: Any, attributes: Mapping[str, Any]) -> tuple[Any, dict[str, Any]]:
    """Copy both export payloads using one collection; propagate failures to the export boundary."""
    scrub = _registered_secret_scrubber(logging_envelope=True)
    if scrub is None:
        safe_body, safe_attributes = deepcopy((body, dict(attributes)))
    else:
        safe_body = (
            body.scrub_caller_text(lambda text: scrub(text, 1))
            if type(body) is _GeneratedLogValue and body.field == "msg"
            else scrub(body, 1)
        )
        safe_attributes = scrub(attributes, 0)
    return (
        str(safe_body) if isinstance(safe_body, str) else safe_body,
        {key: _plain_generated_log_value(value) for key, value in safe_attributes.items()},
    )


def redact_registered_secrets(logger: logging.Logger, method_name: str, event_dict: EventDict) -> EventDict:
    """Copy and scrub normalized diagnostics using existing registrations, regardless of artifact policy.

    Total by construction: a record emitted while the interpreter tears down still reaches a handler,
    and anything this processor lets escape turns that one record into logging's ~26-line
    ``--- Logging error ---`` dump on stderr.
    """
    protocol_level = None
    try:
        # Only a known logging method establishes severity provenance. Caller data
        # under a nested "level" key (or an unexpected root value) is still scrubbed.
        if method_name in ("debug", "info", "warning", "warn", "error", "exception", "critical", "fatal", "notset"):
            protocol_level = structlog.stdlib.add_log_level(logger, method_name, {})["level"]
        scrub = _registered_secret_scrubber(logging_envelope=True, protocol_level=protocol_level)
        return event_dict if scrub is None else scrub(event_dict, 0)
    except Exception:
        # A failed collection, iterator, or renderer must never return raw data.
        # Keep both message slots if present: downstream EventRenamer still needs
        # "event" even when a caller also supplied "msg". Severity comes only from
        # the logging method, never from the failed traversal's data.
        message_keys = [key for key in ("event", "msg") if key in event_dict] or ["event"]
        fallback = dict.fromkeys(message_keys, _FALLBACK_REDACTED_SECRET_PLACEHOLDER)
        if "level" in event_dict and protocol_level is not None:
            fallback["level"] = protocol_level
        return fallback


def redact_codeblock_parameters(logger: logging.Logger, method_name: str, event_dict: EventDict) -> EventDict:
    del logger, method_name
    if current_codeblock_log_redactor() is None:
        return event_dict
    redacted = _redact_codeblock_log_groups((event_dict,), _untrusted_log_keys(event_dict))
    if redacted is None:
        return _blank_codeblock_log_fields(event_dict)
    return redacted[0][0]


def redact_bearer_tokens(logger: logging.Logger, method_name: str, event_dict: EventDict) -> EventDict:
    """Redact Bearer credentials from every top-level string value in the event dict.

    Covers `?token=Bearer%20<jwt>` query strings (e.g. WebSocket connection URLs),
    `Authorization: Bearer <token>` header values, and bare `Bearer <token>` runs in
    exception strings. Bearer credentials nested inside structured kwargs are handled
    by ``redact_sensitive_event_fields`` below, which recurses into their strings.
    """
    for key, value in list(event_dict.items()):
        if type(value) is _GeneratedLogValue and value.field == key:
            event_dict[key] = value.scrub_caller_text(redact_bearer_tokens_in_text)
        elif isinstance(value, str):
            event_dict[key] = redact_bearer_tokens_in_text(value)
    return event_dict


# What a page, a customer, or a model wrote during a run. A line keeps the type and size; the text stays in the run's
# own records.
_RUN_TEXT_LOG_KEYS = frozenset(
    {
        "data_extraction_goal",
        "dialog_message",
        "display_reason",
        "error_code_mapping",
        "evaluation_error",
        "extracted_information",
        "extraction_block_result",
        "extraction_goal_preview",
        "failure_reason",
        "intention",
        "loop_values",
        "marker",
        "navigation_goal",
        "navigation_payload",
        "original_expression",
        "patched_expression",
        "prompt",
        "raw_reason",
        "reasoning",
        "rendered_expression",
        "termination_reason",
        "thoughts",
        "user_errors",
        "user_prompt",
    }
)
_PAGE_ELEMENT_LOG_KEYS = frozenset({"element", "element_dict", "elements"})


def _is_log_metadata(value: object) -> bool:
    """Whether the call has logged type and size itself, for a changed field as {"old": metadata, "new": metadata}."""
    if not isinstance(value, dict):
        return False
    if value.keys() == {"old", "new"}:
        return all(_is_log_metadata(item) for item in value.values())
    sizes = dict(value)
    return (
        sizes.pop("response_type", None) in ("dict", "list", "str", "int", "float", "bool", "NoneType")
        and sizes.keys() <= {"response_keys_count", "response_length"}
        and all(isinstance(size, int) for size in sizes.values())
    )


def _without_run_text(key: object, value: Any) -> Any:
    if key in _RUN_TEXT_LOG_KEYS and value is not None and not isinstance(value, bool):
        return value if _is_log_metadata(value) else llm_response_log_metadata(value)
    if isinstance(value, dict):
        if key in _PAGE_ELEMENT_LOG_KEYS:
            return {name: value[name] for name in ("id", "tagName") if name in value}
        return {name: _without_run_text(name, item) for name, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return type(value)(_without_run_text(key, item) for item in value)
    return value


def replace_run_text(logger: logging.Logger, method_name: str, event_dict: EventDict) -> EventDict:
    """Replace the text of a run by its type and size in the fields above, at any depth.

    Runs after ``redact_sensitive_event_fields``, which has turned models into dicts and broken every cycle.
    """
    for key, value in list(event_dict.items()):
        try:
            event_dict[key] = _without_run_text(key, value)
        except Exception:
            event_dict[key] = REDACTED
    return event_dict


# Where an organization's runs are not recorded, these fields keep a text of one word: an id, a name, a state, a kind.
# An element's id is none of them: a model writes it, and it can quote the page.
_KEPT_TEXT_LOG_KEYS = re.compile(
    r"(?!.*elements?_ids?$)(?:"
    r"(?:.*_)?(?:ids?|types?|status|kind|class|hash|model|engine|provider|phase|outcome|variant|source|mode"
    r"|(?:error|reason|status)_codes?|fp|fingerprint)"
    r"|.+_category|(?:prompt|model|feature|activity|pod|node|tool)_name|(?:llm|feature|cache)_key|parameter_keys?"
    r"|block_labels?|tool|proxy_location|task_queue|namespace|(?:plan_)?tier|cache_scope|(?:desired_)?state|stage"
    r"|method|api_host|served_model_group)"
)
# A request's path holds our routes, ids, and names of settings. Any other path is a file, named by a person or a page.
_API_PATH = re.compile(r"/(?:api/)?v\d+/[\w/-]+", re.ASCII)


def may_log_run_texts(event_dict: Mapping[str, Any]) -> bool:
    context, log_organization = skyvern_context.current(), _log_organization.get()
    named = (
        event_dict.get("organization_id"),
        context.organization_id if context else None,
        log_organization.organization_id if log_organization else None,
    )
    organization_ids = {value for value in named if value and isinstance(value, str)}
    if not organization_ids:
        return True  # Never asked without an organization: the answer is a log line itself.
    try:
        may_record_runs = app.AGENT_FUNCTION.may_record_runs
    except (AttributeError, RuntimeError):
        return True  # Logging starts before the app.
    return all(may_record_runs(organization_id) for organization_id in organization_ids)


def _is_kept_run_log_value(key: str, value: object, constants: tuple[object, ...]) -> bool:
    if value is None or isinstance(value, (bool, int, float, Enum)) or is_generated_log_field(key, value):
        return True
    if isinstance(value, (list, tuple, set, frozenset)):
        return all(_is_kept_run_log_value(key, item, constants) for item in value)
    return isinstance(value, str) and (
        value in constants
        or (_KEPT_TEXT_LOG_KEYS.fullmatch(key) is not None and len(value.split()) < 2)
        or (key == "path" and _API_PATH.fullmatch(value) is not None)
    )


def _traceback_without_messages(exc_info: Any) -> str:
    if isinstance(exc_info, BaseException):
        exc: BaseException | None = exc_info
    else:
        exc = (exc_info if isinstance(exc_info, tuple) else sys.exc_info())[1]
    parts: list[str] = []
    while exc is not None and len(parts) < 20:
        # Without the source lines: a line of a generated script can quote the page.
        frames = [f"{frame.filename}:{frame.lineno} {frame.name}" for frame in traceback.extract_tb(exc.__traceback__)]
        parts.append("\n".join([*frames, f"{type(exc).__module__}.{type(exc).__qualname__}"]))
        exc = exc.__cause__ or (None if exc.__suppress_context__ else exc.__context__)
    return "\n\n".join(reversed(parts))


def _without_run_texts(fields: Mapping[str, Any], constants: tuple[object, ...]) -> EventDict:
    safe: EventDict = {}
    for key, value in fields.items():
        if key == "exc_info" and value:
            safe["exception"] = _traceback_without_messages(value)
        elif _is_kept_run_log_value(key, value, constants):
            safe[key] = value
        else:
            safe[key] = SCRUBBED_VALUE if key == "event" else llm_response_log_metadata(value)
    return safe


def drop_run_texts(logger: logging.Logger, method_name: str, event_dict: EventDict) -> EventDict:
    """Where an organization's runs are not recorded, a line keeps numbers, ids, states, texts of our own code, and a
    single word in the fields of `_KEPT_TEXT_LOG_KEYS`."""
    if may_log_run_texts(event_dict):
        return event_dict
    frame, _ = _find_first_app_frame_and_name(additional_ignores=[__name__])
    # The message of a call with `**fields` stands inside a tuple among the constants.
    groups = (constant if isinstance(constant, tuple) else (constant,) for constant in frame.f_code.co_consts)
    named = (value for name, value in tuple(frame.f_globals.items()) if name.isupper() and isinstance(value, str))
    return _without_run_texts(event_dict, (*chain.from_iterable(groups), *named))


class RunTextLogFilter(logging.Filter):
    """The same for a line of another library, which reaches the handlers without the steps of our own lines."""

    def filter(self, record: logging.LogRecord) -> bool:
        if "_logger" in record.__dict__ or type(record.msg) is _GeneratedLogValue:
            return True
        extras = {key: value for key, value in record.__dict__.items() if key not in _STANDARD_LOG_RECORD_FIELDS}
        if may_log_run_texts(extras):
            return True
        # With arguments beside it, the message is the library's own template.
        constants = (record.msg,) if record.args else ()
        fields = {**extras, "event": str(record.msg), "exc_info": record.exc_info}
        safe = _without_run_texts(
            add_error_processor(logging.getLogger(record.name), record.levelname.lower(), fields), constants
        )
        for key in extras:
            del record.__dict__[key]
        record.msg = _GeneratedLogValue("msg", ((safe.pop("event"), True),))
        record.args = ()
        record.exc_info = record.exc_text = record.stack_info = None
        record.__dict__.update({key: value for key, value in safe.items() if value is not None})
        return True


# Free-text fields that carry a failing request's URL: Playwright and aiohttp errors and rendered tracebacks.
_URL_TEXT_LOG_KEYS = frozenset({"error", "exception", "error_message", "failure_reason"})
_PRINTED_OBJECT_LOG_KEYS = frozenset({"locator", "element"})
# Rendered from run parameters, so each can hold any value that its template names; a short hash still groups lines.
_HASHED_LOG_KEYS = frozenset({"cache_key_value", "previous_sequential_key", "sequential_key"})


def strip_url_query_strings(logger: logging.Logger, method_name: str, event_dict: EventDict) -> EventDict:
    """Keep only query key names in top-level URL fields and in URLs inside error text, and hash rendered keys;
    runs before ``skyvern_logs_processor``, so the emitted line and the run's context.log carry the same text."""
    for key, value in list(event_dict.items()):
        try:
            if key in _HASHED_LOG_KEYS and isinstance(value, str):
                event_dict[key] = "sha256:" + hashlib.sha256(value.encode()).hexdigest()[:12]
            elif key in _URL_TEXT_LOG_KEYS and isinstance(value, str):
                event_dict[key] = strip_url_queries_in_text(value)
            elif key in _PRINTED_OBJECT_LOG_KEYS and isinstance(value, str):
                event_dict[key] = strip_url_queries_in_printed_object(value)
            elif not is_url_log_key(key):
                continue
            elif isinstance(value, str):
                event_dict[key] = strip_url_query(value)
            elif isinstance(value, (list, tuple)):
                event_dict[key] = [strip_url_query(item) if isinstance(item, str) else item for item in value]
        except Exception:
            event_dict[key] = REDACTED
    return event_dict


def redact_sensitive_event_fields(logger: logging.Logger, method_name: str, event_dict: EventDict) -> EventDict:
    """Mask sensitive-named kwargs (auth headers, tokens, credentials) before rendering.

    Reuses the shared field redactor so structured kwargs such as
    ``headers={"Authorization": ...}``, ``payload={...}``, or ``response_body={...}``
    are masked before JSON serialization.
    Top-level keys whose name is sensitive are masked outright; every other
    non-string value is redacted recursively — models, tuples and sets included,
    since the formatter renders those in full too. Plain string values are left to
    the bearer / registered-secret redactors above.

    Each kwarg is guarded independently: a caller-supplied container whose iteration
    raises must not take down the whole log call, so it fails closed to ``REDACTED``.
    """
    for key, value in list(event_dict.items()):
        try:
            if is_sensitive_key(key):
                event_dict[key] = REDACTED
            elif is_proxy_observability_key(key):
                event_dict[key] = redact_proxy_observability_value(key, value)
            elif not isinstance(value, str):
                event_dict[key] = redact_sensitive_fields(value)
        except Exception:
            event_dict[key] = REDACTED
    return event_dict


def _compact_action(action: Any) -> Any:
    """The few fields a log line needs to correlate. Anything else belongs in the database."""
    if isinstance(action, (str, int, float, bool, dict, list, type(None))):
        return action
    return {
        "id": getattr(action, "action_id", None),
        "type": str(getattr(action, "action_type", type(action).__name__)),
        "element_id": getattr(action, "element_id", None),
    }


def _result_summary(results: Any) -> dict[str, Any]:
    summary: dict[str, Any] = {
        "count": len(results),
        "success": all(getattr(r, "success", False) for r in results),
    }
    if exception_types := [t for r in results if (t := getattr(r, "exception_type", None))]:
        summary["exception_types"] = exception_types
    return summary


def compact_action_objects(logger: logging.Logger, method_name: str, event_dict: EventDict) -> EventDict:
    """Compact verbose Action / ActionResult kwargs to a few key fields.

    LOG.info(..., action=action, ...) was emitting ~3 KB per line because the
    Action dataclass dumps 25+ attributes including LLM-generated reasoning /
    intention / response strings. Full action data is persisted to the DB and
    queryable there; logs only need enough to correlate.

    ``actions=`` is handled the same way for the same reason: a batch of ten renders ten full
    reprs. For the action and result keys it handles, the compaction also keeps typed text and
    extracted data out of the line; it inspects only those fixed keys, so a call site that logs an
    action under another key must log ids and types itself. Credential redaction is the job of
    ``redact_sensitive_event_fields`` and ``redact_registered_secrets``.
    """
    action = event_dict.get("action")
    if action is not None and not isinstance(action, (str, int, float, bool, dict, list, type(None))):
        try:
            event_dict["action"] = _compact_action(action)
        except Exception:
            pass

    actions = event_dict.get("actions")
    if isinstance(actions, (list, tuple)) and actions:
        try:
            event_dict["actions"] = [_compact_action(item) for item in actions]
        except Exception:
            pass

    # Each Action carries typed text and each ActionResult its data, extracted values included.
    actions_and_results = event_dict.get("actions_and_results")
    if isinstance(actions_and_results, (list, tuple)) and actions_and_results:
        try:
            event_dict["actions_and_results"] = [
                {"action": _compact_action(action), **_result_summary(results)}
                for action, results in actions_and_results
            ]
        except Exception:
            pass

    action_results = event_dict.get("action_results")
    if isinstance(action_results, (list, tuple)) and action_results:
        try:
            event_dict["action_results"] = _result_summary(action_results)
        except Exception:
            pass

    action_result = event_dict.get("action_result")
    if isinstance(action_result, list) and action_result:
        try:
            event_dict["action_result"] = _result_summary(action_result)
        except Exception:
            pass

    return event_dict


def skyvern_logs_processor(logger: logging.Logger, method_name: str, event_dict: EventDict) -> EventDict:
    """
    A custom processor to add skyvern logs to the context
    """
    if method_name not in ["info", "warning", "error", "critical", "exception"]:
        return event_dict

    context = skyvern_context.current()
    if context:
        log_entry = dict(event_dict)
        # Attribution envelopes are internal-only; context logs become downloadable run artifacts.
        for _attribution_key in INTERNAL_ATTRIBUTION_ENVELOPE_KEYS:
            log_entry.pop(_attribution_key, None)
        if workflow_run_id := log_entry.get("workflow_run_id"):
            attempt_number = skyvern_context.current_workflow_log_attempt(workflow_run_id)
            if attempt_number is not None:
                log_entry["workflow_run_attempt_number"] = attempt_number
        context.log.append(log_entry)

    return event_dict


def sample_logs_processor(logger: logging.Logger, method_name: str, event_dict: EventDict) -> EventDict:
    """Probabilistically drop INFO call sites marked ``sampling=True`` for configured orgs.

    Placed after ``skyvern_logs_processor`` so the full line is still captured in
    ``context.log`` (persisted to the per-run S3 log artifact); only the stdout /
    Datadog stream is thinned. The ``sampling`` marker never ships downstream, and
    WARN/ERROR are never dropped even when marked.
    """
    if not event_dict.pop("sampling", False):
        return event_dict
    if method_name != "info":
        return event_dict

    context = skyvern_context.current()
    organization_id = context.organization_id if context else None
    if organization_id not in settings.LOG_SAMPLING_ORG_IDS:
        return event_dict

    if random.random() < settings.LOG_SAMPLING_RATE:
        return event_dict
    raise structlog.DropEvent


def add_filename_section(logger: logging.Logger, method_name: str, event_dict: EventDict) -> EventDict:
    """
    Add a fixed-width, bracketed filename:lineno section after the log level for console logs.
    """
    filename = event_dict.get("filename", "")
    lineno = event_dict.get("lineno", "")
    padded = f"[{filename:<30}:{lineno:<4}]" if filename else "[unknown        ]"
    event_dict["file"] = _GeneratedLogValue("file", ((padded, True),))
    event_dict.pop("filename", None)
    event_dict.pop("lineno", None)
    return event_dict


class CustomConsoleRenderer(structlog.dev.ConsoleRenderer):
    """
    Show the bracketed filename:lineno section after the log level for console logs, and
    colorize it.
    """

    def __init__(self) -> None:
        super().__init__(sort_keys=False)

    def __call__(self, logger: logging.Logger, name: str, event_dict: EventDict) -> str:
        file_section = event_dict.pop("file", "")
        file_section_colored = f"\x1b[90m{file_section}\x1b[0m" if file_section else ""
        rendered = super().__call__(logger, name, event_dict)
        first_bracket = rendered.find("]")

        if first_bracket != -1:
            return rendered[: first_bracket + 1] + f" {file_section_colored}" + rendered[first_bracket + 1 :]
        else:
            return f"{file_section_colored} {rendered}"


def add_error_processor(logger: logging.Logger, method_name: str, event_dict: EventDict) -> EventDict:
    """
    A custom processor extending error logs with additional info
    """
    exc_info = event_dict.get("exc_info")

    if exc_info:
        if exc_info is True:
            exc_info = sys.exc_info()

        if isinstance(exc_info, tuple) and len(exc_info) >= 2:
            exc_type = exc_info[0]
            exc_traceback: TracebackType | None = exc_info[2] if len(exc_info) >= 3 else None

            if exc_type is not None:
                # Get the fully qualified exception name (module.ClassName)
                error_type = (
                    f"{exc_type.__module__}.{exc_type.__name__}"
                    if hasattr(exc_type, "__module__")
                    else exc_type.__name__
                )
                event_dict["error_type"] = error_type

                # Categorize the exception
                category = _categorize_exception(exc_type, exc_type.__name__)
                event_dict["error_category"] = category

                # Generate exception hash from stack trace (stable identifier)
                if exc_traceback is not None:
                    exc_hash = _generate_exception_hash(exc_type, exc_traceback)
                    event_dict["exception_hash"] = exc_hash

    return event_dict


def exception_log_fields(exc: BaseException) -> dict[str, str]:
    """The error_type/error_category/exception_hash fields add_error_processor derives from exc_info.

    For callsites that want these dashboard fields on a log line that deliberately omits the
    traceback (e.g. a warning downgraded from an exception log).
    """
    exc_type = type(exc)
    fields = {
        "error_type": f"{exc_type.__module__}.{exc_type.__name__}",
        "error_category": _categorize_exception(exc_type, exc_type.__name__),
    }
    if exc.__traceback__ is not None:
        fields["exception_hash"] = _generate_exception_hash(exc_type, exc.__traceback__)
    return fields


def _generate_exception_hash(exc_type: type, tb: TracebackType) -> str:
    """
    Generate a stable hash for an exception based on:
    - Exception type
    - Stack trace (filename, line number, function name)

    Excludes dynamic data like error messages to ensure the same
    error from the same location always produces the same hash.
    """
    hasher = hashlib.sha256()

    hasher.update(f"{exc_type.__module__}.{exc_type.__name__}".encode())

    current_tb: TracebackType | None = tb
    while current_tb is not None:
        frame = current_tb.tb_frame
        code = frame.f_code

        filename = Path(code.co_filename).name
        lineno = current_tb.tb_lineno
        func_name = code.co_name
        hasher.update(f"{filename}:{lineno}:{func_name}".encode())

        current_tb = current_tb.tb_next

    return hasher.hexdigest()[:16]


def _categorize_exception(exc_type: type, exc_name: str) -> str:
    """
    Categorize an exception into TRANSIENT, BUG, or ERROR.

    TRANSIENT: Network/IO errors that might succeed on retry
    BUG: Programming errors indicating bugs
    ERROR: Everything else
    """
    # Check if it's a subclass of known exception types
    # TRANSIENT - IO and network related errors
    transient_exceptions = (
        IOError,
        OSError,
        ConnectionError,
        TimeoutError,
        ConnectionRefusedError,
        ConnectionAbortedError,
        ConnectionResetError,
        BrokenPipeError,
    )

    # BUG - Programming errors that indicate bugs
    bug_exceptions = (
        ZeroDivisionError,
        AttributeError,
        TypeError,
        KeyError,
        IndexError,
        NameError,
        AssertionError,
        NotImplementedError,
        RecursionError,
        UnboundLocalError,
        IndentationError,
        SyntaxError,
    )

    # Check for common HTTP/network library exceptions by name
    # (to avoid import dependencies)
    transient_patterns = [
        "HTTPError",
        "RequestException",
        "Timeout",
        "ConnectionError",
        "ConnectTimeout",
        "ReadTimeout",
        "ProxyError",
        "SSLError",
        "ChunkedEncodingError",
        "ContentDecodingError",
        "StreamConsumedError",
        "RetryError",
        "MaxRetryError",
        "URLError",
        "ProtocolError",
    ]

    # Check if exception is a subclass of transient exceptions
    try:
        if issubclass(exc_type, transient_exceptions):
            return "TRANSIENT"
    except TypeError:
        pass

    # Check if exception is a subclass of bug exceptions
    try:
        if issubclass(exc_type, bug_exceptions):
            return "BUG"
    except TypeError:
        pass

    # Check exception name against patterns
    for pattern in transient_patterns:
        if pattern in exc_name:
            return "TRANSIENT"

    # Default to ERROR for everything else
    return "ERROR"


_INTERPRETER_TRACEBACK_HOOK_MARKER = "_skyvern_interpreter_traceback_hook"
_UNRAISABLE_OBJECT_REPR_CHARS = 512
_INTERPRETER_HOOK_REENTRY = threading.local()


def _log_interpreter_traceback(
    msg: str,
    exc_info: tuple[type[BaseException] | None, BaseException | None, TracebackType | None],
    *,
    raise_on_logging_error: bool = False,
    **fields: Any,
) -> bool:
    """Emit one structured record for a traceback the interpreter would print to stderr.

    Returns False when the caller must fall back to the hook it replaced.
    Callers that need a redacted fallback can let logging failures propagate.
    """
    exc_type, exc_value, exc_traceback = exc_info
    if exc_type is None or exc_value is None:
        return False
    # These hooks fire from arbitrary garbage-collection points, so emitting can itself trigger a
    # collection whose finalizer raises another unraisable. Without this guard that recurses until
    # the stack is exhausted.
    if getattr(_INTERPRETER_HOOK_REENTRY, "active", False):
        return False
    _INTERPRETER_HOOK_REENTRY.active = True
    try:
        logging.getLogger("skyvern.interpreter").error(
            msg,
            exc_info=(exc_type, exc_value, exc_traceback),
            extra={key: value for key, value in fields.items() if value is not None},
        )
    except Exception:
        if raise_on_logging_error:
            raise
        return False
    finally:
        _INTERPRETER_HOOK_REENTRY.active = False
    return True


def _unraisable_object_repr(obj: Any) -> str | None:
    # CPython folds the object's repr into err_msg instead of setting `object` in some finalizer
    # paths, so None here is normal and the field is dropped rather than rendered as "None".
    if obj is None:
        return None
    try:
        return str(_truncate_log_value(repr(obj), _UNRAISABLE_OBJECT_REPR_CHARS))
    except BaseException:
        return "<unrepresentable>"


def _install_interpreter_traceback_hooks() -> None:
    """Route the tracebacks the interpreter writes straight to stderr through the logging stack.

    ``sys.excepthook``, ``threading.excepthook`` and ``sys.unraisablehook`` bypass ``logging``
    entirely and print a multi-line traceback to stderr. A line-oriented collector bills each
    frame as its own event, so one exception lands as ~30 unstitched events carrying none of the
    ``error_type``/``exception_hash`` fields ``add_error_processor`` derives — which is what
    ``exception_hash`` grouping and any error-rate threshold on the service are read against.
    """
    previous_excepthook = sys.excepthook
    if not getattr(previous_excepthook, _INTERPRETER_TRACEBACK_HOOK_MARKER, False):

        def excepthook(
            exc_type: type[BaseException],
            exc_value: BaseException,
            exc_traceback: TracebackType | None,
        ) -> None:
            if issubclass(exc_type, (KeyboardInterrupt, SystemExit)) or not _log_interpreter_traceback(
                "Uncaught exception", (exc_type, exc_value, exc_traceback)
            ):
                previous_excepthook(exc_type, exc_value, exc_traceback)

        setattr(excepthook, _INTERPRETER_TRACEBACK_HOOK_MARKER, True)
        sys.excepthook = excepthook

    previous_threading_excepthook = threading.excepthook
    if not getattr(previous_threading_excepthook, _INTERPRETER_TRACEBACK_HOOK_MARKER, False):
        # Typed Any like codeblock_runner's unraisable hook: neither hook argument has a type
        # CPython exposes at runtime, and these annotations are evaluated at import time.
        def threading_excepthook(args: Any) -> None:
            # threading's default hook drops SystemExit silently; keep that.
            if args.exc_type is SystemExit or not _log_interpreter_traceback(
                "Uncaught exception in thread",
                (args.exc_type, args.exc_value, args.exc_traceback),
                thread_name=args.thread.name if args.thread is not None else None,
            ):
                previous_threading_excepthook(args)

        setattr(threading_excepthook, _INTERPRETER_TRACEBACK_HOOK_MARKER, True)
        threading.excepthook = threading_excepthook

    previous_unraisable_hook = sys.unraisablehook
    if not getattr(previous_unraisable_hook, _INTERPRETER_TRACEBACK_HOOK_MARKER, False):
        is_finalizing = sys.is_finalizing
        write_stderr = os.write

        def unraisablehook(unraisable: Any) -> None:
            if not is_finalizing():
                with suppress(BaseException):
                    if not _log_interpreter_traceback(
                        "Exception ignored in interpreter callback",
                        (unraisable.exc_type, unraisable.exc_value, unraisable.exc_traceback),
                        raise_on_logging_error=True,
                        unraisable_err_msg=unraisable.err_msg,
                        unraisable_object=_unraisable_object_repr(unraisable.object),
                    ):
                        previous_unraisable_hook(unraisable)
                    return

            # At exit or after a logging failure, raw exception text could bypass redaction.
            try:
                write_stderr(2, b"Exception ignored in interpreter callback (details withheld)\n")
            except OSError:
                pass

        setattr(unraisablehook, _INTERPRETER_TRACEBACK_HOOK_MARKER, True)
        sys.unraisablehook = unraisablehook


_OUTBOUND_URL = re.compile(r"https?://[^\s\"'<>]+", re.IGNORECASE)
_OPAQUE_PATH_SEGMENT = re.compile(
    r"(?i)(?:[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}|[0-9a-f]{16,}|(?=[a-z0-9_-]*[0-9])[a-z0-9_-]{24,})"
)
_sensitive_url_path_prefixes: set[str] = set()


def register_sensitive_url_path_prefix(prefix: str) -> None:
    if not prefix.startswith("/") or not prefix.endswith("/") or "?" in prefix or "#" in prefix:
        raise ValueError("Sensitive URL path prefix must be an absolute path ending in /")
    _sensitive_url_path_prefixes.add(prefix)


class _OutboundURLLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        if record.name != "httpx" and not record.name.startswith("httpcore"):
            return True
        try:
            message = record.getMessage()

            def redact(match: re.Match[str]) -> str:
                url = urlsplit(match.group())
                path = url.path
                indexes = [(path.find(prefix), prefix) for prefix in _sensitive_url_path_prefixes if prefix in path]
                if indexes:
                    index, prefix = min(indexes)
                    return urlunsplit((url.scheme, url.netloc, path[: index + len(prefix)] + "[REDACTED]", "", ""))
                path = "/".join(
                    "[REDACTED]" if _OPAQUE_PATH_SEGMENT.fullmatch(part) else part for part in path.split("/")
                )
                return urlunsplit((url.scheme, url.netloc, path, "[REDACTED]" if url.query else "", url.fragment))

            record.msg, record.args = _OUTBOUND_URL.sub(redact, message), ()
        except Exception:  # noqa: BLE001 - fail closed when rendering or parsing fails.
            record.msg, record.args = "outbound log suppressed (unrenderable)", ()
        return True


_OUTBOUND_URL_LOG_FILTER = _OutboundURLLogFilter()


def setup_logger() -> None:
    """
    Setup the logger with the specified format
    """
    global _entrypoint  # noqa: PLW0603
    _entrypoint = _get_entrypoint()

    # logging.config.dictConfig(logging_config)
    renderer = render_bounded_json if settings.JSON_LOGGING else CustomConsoleRenderer()
    additional_processors = (
        [
            redact_bearer_tokens,
            # After compaction: that pass is a log-volume control that trims Action
            # models down to a few fields, and redaction would otherwise expand them
            # into full dicts before it ran.
            compact_action_objects,
            redact_sensitive_event_fields,
            redact_codeblock_parameters,
            structlog.processors.EventRenamer("msg"),
            add_log_context,
            _LogCallsiteParameterAdder(
                {
                    structlog.processors.CallsiteParameter.PATHNAME,
                    structlog.processors.CallsiteParameter.FILENAME,
                    structlog.processors.CallsiteParameter.MODULE,
                    structlog.processors.CallsiteParameter.FUNC_NAME,
                    structlog.processors.CallsiteParameter.LINENO,
                }
            ),
        ]
        if settings.JSON_LOGGING
        else [
            redact_bearer_tokens,
            compact_action_objects,
            redact_sensitive_event_fields,
            redact_codeblock_parameters,
            add_log_context,
            _LogCallsiteParameterAdder(
                {
                    structlog.processors.CallsiteParameter.FILENAME,
                    structlog.processors.CallsiteParameter.LINENO,
                }
            ),
            add_filename_section,
        ]
    )
    LOG_LEVEL_VAL = LOGGING_LEVEL_MAP.get(settings.LOG_LEVEL, logging.INFO)

    structlog.configure(
        wrapper_class=structlog.make_filtering_bound_logger(LOG_LEVEL_VAL),
        logger_factory=structlog.stdlib.LoggerFactory(),
        processors=[
            redact_private_log_event,
            _add_log_level,
            _LogTimeStamper(fmt="iso"),
            _add_entrypoint,
            add_error_processor,
            drop_run_texts,
            structlog.processors.format_exc_info,
        ]
        + additional_processors
        + [
            replace_run_text,
            # Models and containers must be normalized before value scrubbing;
            # capture only copied, scrubbed values for later artifact serialization.
            redact_registered_secrets,
            strip_url_query_strings,
            redact_private_log_event,
            skyvern_logs_processor,
            sample_logs_processor,
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
    )
    # Foreign stdlib records never run the structlog chain above, so without these two a
    # record reaches Datadog with an empty message (its remapper reads `msg`, not `event`)
    # and no `organization_id` to group on.
    foreign_msg_chain: list[Processor] = (
        [structlog.processors.EventRenamer("msg"), add_log_context] if settings.JSON_LOGGING else [add_log_context]
    )

    handler = logging.StreamHandler()
    handler.addFilter(_OUTBOUND_URL_LOG_FILTER)
    handler.addFilter(PrivateRequestLogFilter())
    handler.addFilter(RunTextLogFilter())
    handler.setFormatter(
        structlog.stdlib.ProcessorFormatter(
            foreign_pre_chain=[
                # Without this, `extra={...}` on a stdlib log call is silently dropped
                # and never becomes a queryable attribute. Modules that run in images
                # without structlog installed have no other route to structured fields.
                structlog.stdlib.ExtraAdder(),
                redact_private_foreign_event,
                add_error_processor,
                structlog.processors.format_exc_info,
                redact_sensitive_event_fields,
                replace_run_text,
                strip_url_query_strings,
            ]
            + foreign_msg_chain,
            processors=[
                _add_log_level,
                structlog.stdlib.add_logger_name,
                structlog.stdlib.ProcessorFormatter.remove_processors_meta,
                _LogTimeStamper(fmt="iso"),
                # Every record on this handler — native structlog AND foreign stdlib (temporal,
                # asyncio, sqlalchemy, uvicorn) — is serialized here, so this is the one seam that
                # covers both. `format_exc_info` in `foreign_pre_chain` has already rendered
                # exc_info to a string by now, so a secret in the exception text is reachable.
                # These stay duplicated in the structlog chain above on purpose: that pass also
                # guards `context.log`, which is persisted to the per-run S3 log artifact.
                # Native records are already redacted before `context.log`; foreign records get
                # their one field-redaction pass in `foreign_pre_chain`. Keep this shared
                # renderer chain unchanged so native structured values are not walked twice.
                redact_bearer_tokens,
                redact_registered_secrets,
                redact_codeblock_parameters,
                redact_private_log_event,
                *([escape_reserved_log_keys] if settings.JSON_LOGGING else []),
                renderer,
            ],
        )
    )
    root_logger = logging.getLogger()
    for name in (
        "httpx",
        "httpcore",
        "httpcore.connection",
        "httpcore.http11",
        "httpcore.http2",
        "httpcore.proxy",
        "httpcore.socks",
    ):
        logger = logging.getLogger(name)
        if _OUTBOUND_URL_LOG_FILTER not in logger.filters:
            logger.addFilter(_OUTBOUND_URL_LOG_FILTER)
    root_logger.handlers.clear()
    root_logger.addHandler(handler)
    # Root at WARNING so third-party loggers (temporalio, grpc, litellm, …)
    # only surface warnings and errors.  Our packages get the configured level.
    root_logger.setLevel(logging.WARNING)
    for name in ("skyvern", "cloud", "workers", "scripts", "browser_controller", "codeblock"):
        logging.getLogger(name).setLevel(LOG_LEVEL_VAL)

    # uvicorn calls logging.config.dictConfig(LOGGING_CONFIG) during its own
    # startup, which RESETS the disabled flag on these loggers back to False.
    # setLevel() survives because uvicorn's default config sets level=INFO,
    # which is below WARNING/CRITICAL — our higher levels stay in effect when
    # __main__.py also passes a no-op log_config to uvicorn.run().
    logging.getLogger("uvicorn.error").setLevel(logging.WARNING)
    logging.getLogger("uvicorn.access").setLevel(logging.CRITICAL)

    # Suppress noisy websockets library INFO logs ("connection open", "connection closed")
    # These are high-volume and not useful for debugging
    logging.getLogger("websockets").setLevel(logging.WARNING)
    logging.getLogger("websockets.server").setLevel(logging.WARNING)
    logging.getLogger("websockets.client").setLevel(logging.WARNING)
    logging.getLogger("websockets.legacy").setLevel(logging.WARNING)
    logging.getLogger("websockets.legacy.server").setLevel(logging.WARNING)

    # Anthropic Bedrock SDK emits high-volume WARN noise; keep only its errors.
    logging.getLogger("anthropic").setLevel(logging.ERROR)

    # Mute LiteLLM's high-volume library logs; our own LLM handler already logs calls/errors.
    logging.getLogger("LiteLLM").setLevel(logging.CRITICAL)
    logging.getLogger("LiteLLM Router").setLevel(logging.CRITICAL)
    logging.getLogger("LiteLLM Proxy").setLevel(logging.CRITICAL)

    # pypdf reports recoverable per-font and per-object decode problems while it keeps parsing, some at
    # ERROR (one "Advanced encoding ... not implemented yet" per font per page); lower this locally only
    # to debug one PDF's extraction.
    logging.getLogger("pypdf").setLevel(logging.CRITICAL)

    # The OTLP gRPC exporter logs a WARNING per retry and an ERROR per dropped batch when its
    # endpoint is unreachable; raise its threshold via OTEL_EXPORTER_LOG_LEVEL (default WARNING) to
    # drop that spam where the endpoint is intentionally unavailable, keeping it visible elsewhere.
    logging.getLogger("opentelemetry.exporter.otlp.proto.grpc.exporter").setLevel(
        LOGGING_LEVEL_MAP.get(settings.OTEL_EXPORTER_LOG_LEVEL.upper(), logging.WARNING)
    )

    # Drop asyncio's orphaned-future noise from torn-down Playwright driver pipes (logged at
    # ERROR but non-actionable). setup_logger may run more than once (uvicorn reload), so keep
    # exactly one instance instead of stacking duplicates.
    asyncio_logger = logging.getLogger("asyncio")
    asyncio_logger.filters = [f for f in asyncio_logger.filters if not isinstance(f, _DriverPipeNoiseFilter)]
    asyncio_logger.addFilter(_DriverPipeNoiseFilter())

    # CPython prints "coroutine ... was never awaited" from the coroutine's __del__, so the
    # file:line it carries is wherever the collector happened to run -- botocore, asyncio, sys:1 --
    # and never the code that dropped it. Origin tracking makes the warning name the creating frame
    # instead; depth 1 measures at +57ns per coroutine creation on 3.11, 78.8 -> 136.0 (SKY-15069).
    sys.set_coroutine_origin_tracking_depth(1)

    # Last, so the handler these hooks log through is already installed.
    _install_interpreter_traceback_hooks()

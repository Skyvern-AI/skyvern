from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, Literal

import structlog
from fastmcp.server.dependencies import get_http_request
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from mcp_types.version import MODERN_PROTOCOL_VERSIONS
from starlette.requests import Request

from skyvern import analytics
from skyvern.cli.core.perception_telemetry import MCPPerceptionCounters, perception_counters_scope
from skyvern.cli.core.result import drop_pending_attach
from skyvern.forge.sdk.forge_log import current_codeblock_log_redactor

LOG = structlog.get_logger(__name__)

MCPServerMode = Literal["embedded", "local_cli", "cloud_hosted"]

UNKNOWN_MCP_CLIENT = "unknown"

_MAX_CLIENT_INFO_CHARS = 200
_CLIENT_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._ /-]{0,63}")
_CLIENT_VERSION = re.compile(r"v?\d+(?:\.\d+){0,3}(?:-(?:alpha|beta|rc)\.?\d*)?|unknown")
_USER_AGENT_PRODUCT = re.compile(r"[A-Za-z][A-Za-z0-9._-]{0,40}/\d+(?:\.\d+){0,3}(?:-(?:alpha|beta|rc)\d+)?")


def _sanitize_client_info_value(value: str) -> str:
    # Bound before escaping so a huge client-controlled string does not
    # allocate an arbitrarily large intermediate during `.replace()`.
    sanitized = value[: _MAX_CLIENT_INFO_CHARS * 2].replace("\r", "\\r").replace("\n", "\\n")
    if len(sanitized) <= _MAX_CLIENT_INFO_CHARS:
        return sanitized
    return f"{sanitized[:_MAX_CLIENT_INFO_CHARS]}... [truncated]"


def _sanitize_user_agent(value: str) -> str | None:
    products = [token for token in value.split() if _USER_AGENT_PRODUCT.fullmatch(token)]
    return " ".join(products[:4]) or None


@dataclass(frozen=True)
class MCPRuntimeConfig:
    server_mode: MCPServerMode = "embedded"
    transport: str | None = None
    boot_ready_callback: Callable[[], None] | None = None


_runtime_config = MCPRuntimeConfig()


def configure_mcp_telemetry_runtime(
    server_mode: MCPServerMode,
    transport: str | None,
    boot_ready_callback: Callable[[], None] | None = None,
) -> None:
    global _runtime_config
    _runtime_config = MCPRuntimeConfig(
        server_mode=server_mode,
        transport=transport,
        boot_ready_callback=boot_ready_callback,
    )


def reset_mcp_telemetry_runtime() -> None:
    configure_mcp_telemetry_runtime(server_mode="embedded", transport=None)


def _resolve_http_request() -> Request | None:
    try:
        return get_http_request()
    except RuntimeError:
        return None


def _resolve_organization_id(request: Request | None) -> str | None:
    if request is None:
        return None
    return getattr(request.state, "organization_id", None)


def _resolve_distinct_id(organization_id: str | None) -> tuple[str, str]:
    if organization_id:
        return f"org:{organization_id}", "organization_id"
    return analytics.settings.ANALYTICS_ID, "analytics_id"


def _resolve_request_id(context: MiddlewareContext[Any]) -> str | None:
    fastmcp_context = context.fastmcp_context
    if fastmcp_context is None:
        return None
    with suppress(RuntimeError):
        return fastmcp_context.request_id
    return None


def _resolve_session_id(context: MiddlewareContext[Any]) -> str | None:
    fastmcp_context = context.fastmcp_context
    if fastmcp_context is None:
        return None
    with suppress(RuntimeError):
        # The 2026-07-28 protocol has no sessions; FastMCP makes up a new ID for every request.
        if fastmcp_context.session.protocol_version in MODERN_PROTOCOL_VERSIONS:
            return None
        return fastmcp_context.session_id
    return None


def _resolve_client_id(context: MiddlewareContext[Any]) -> str | None:
    fastmcp_context = context.fastmcp_context
    if fastmcp_context is None:
        return None
    with suppress(RuntimeError):
        return fastmcp_context.client_id
    return None


def _client_info_fields(client_info: Any) -> tuple[str, str] | None:
    name = getattr(client_info, "name", None)
    if not isinstance(name, str) or not name:
        return None
    version = getattr(client_info, "version", None)
    if not isinstance(version, str) or not version:
        version = UNKNOWN_MCP_CLIENT
    return _sanitize_client_info_value(name), _sanitize_client_info_value(version)


def _resolve_client_info(context: MiddlewareContext[Any]) -> tuple[str, str]:
    """clientInfo from the initialize message, else the session's stored client params.

    Clients may omit or malform clientInfo — fall back to "unknown", never raise.
    """
    params = getattr(context.message, "params", None)
    fields = _client_info_fields(getattr(params, "client_info", None))
    if fields is None and context.fastmcp_context is not None:
        with suppress(RuntimeError):
            client_params = getattr(context.fastmcp_context.session, "client_params", None)
            fields = _client_info_fields(getattr(client_params, "client_info", None))
    return fields or (UNKNOWN_MCP_CLIENT, UNKNOWN_MCP_CLIENT)


def _content_text_bytes(content_block: Any) -> int:
    text = getattr(content_block, "text", None)
    if not isinstance(text, str):
        return 0
    return len(text.encode("utf-8"))


def _capture_mcp_event(
    event_name: str,
    *,
    operation: str,
    context: MiddlewareContext[Any],
    ok: bool,
    tool_name: str | None = None,
    prompt_name: str | None = None,
    error_type: str | None = None,
    duration_ms: float | None = None,
    response_bytes: int | None = None,
    perception_counters: MCPPerceptionCounters | None = None,
) -> None:
    if current_codeblock_log_redactor() is not None:
        return
    request = _resolve_http_request()
    organization_id = _resolve_organization_id(request)
    distinct_id, distinct_id_source = _resolve_distinct_id(organization_id)
    client_name, client_version = _resolve_client_info(context)
    hosted = _runtime_config.server_mode == "cloud_hosted"
    if hosted:
        client_name = client_name if _CLIENT_NAME.fullmatch(client_name) else "other"
        client_version = client_version if _CLIENT_VERSION.fullmatch(client_version) else UNKNOWN_MCP_CLIENT

    data: dict[str, Any] = {
        **analytics.analytics_metadata(),
        "operation": operation,
        "ok": ok,
        "runtime_mode": _runtime_config.server_mode,
        "transport": _runtime_config.transport,
        "is_http": request is not None,
        "request_path": str(request.url.path) if request is not None else None,
        "request_method": str(request.method) if request is not None else None,
        "organization_id": organization_id,
        "distinct_id_source": distinct_id_source,
        "request_id": None if hosted else _resolve_request_id(context),
        "session_id": None if hosted else _resolve_session_id(context),
        "client_id": None if hosted else _resolve_client_id(context),
        "client_name": client_name,
        "client_version": client_version,
    }

    # The hosted API also uses this server in-process, without an HTTP client.
    hosted_request = request if hosted else None
    if hosted_request is not None:
        data["user_agent"] = _sanitize_user_agent(hosted_request.headers.get("user-agent", ""))
    for key, name in (("tool", tool_name), ("prompt", prompt_name)):
        if name is None:
            continue
        if hosted and (not isinstance(name, str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,64}", name)):
            name = "invalid"
        data[key] = name
    if error_type is not None:
        data["error_type"] = error_type
    if duration_ms is not None:
        data["duration_ms"] = duration_ms
    if response_bytes is not None:
        data["response_bytes"] = response_bytes
    if perception_counters is not None:
        data.update(perception_counters.event_fields())

    analytics.capture(
        event_name,
        data=data,
        distinct_id=distinct_id,
        api_key=analytics.settings.MCP_POSTHOG_PROJECT_API_KEY,
        host=analytics.settings.MCP_POSTHOG_PROJECT_HOST,
        developer_telemetry=hosted_request is not None,
    )


def _extract_ok(payload: Any) -> bool | None:
    if isinstance(payload, dict):
        candidate = payload.get("ok")
        if isinstance(candidate, bool):
            return candidate
    return None


def _resolve_tool_call_outcome(result: Any) -> tuple[bool, str | None]:
    is_error = getattr(result, "is_error", None)
    if not isinstance(is_error, bool):
        is_error = False

    # A FastMCP ToolResult exposes the tool's dict via `structured_content`, not
    # `data`, so a tool (or the argument-validation middleware) reporting failure
    # with `ok=False` must be read there too, or the failure is miscounted as ok.
    payload = getattr(result, "data", None)
    result_ok = _extract_ok(payload)
    if result_ok is None:
        payload = getattr(result, "structured_content", None)
        result_ok = _extract_ok(payload)

    ok = not is_error and result_ok is not False
    if ok or _runtime_config.server_mode != "cloud_hosted":
        return ok, None
    error = payload.get("error") if isinstance(payload, dict) else None
    code = error.get("code") if isinstance(error, dict) else None
    return False, code if isinstance(code, str) and re.fullmatch(r"[A-Z][A-Z0-9_]{1,63}", code) else "ToolError"


class MCPTelemetryMiddleware(Middleware):
    async def on_initialize(
        self,
        context: MiddlewareContext[Any],
        call_next: CallNext[Any, Any],
    ) -> Any:
        return await self._record_connection("initialize", context, call_next)

    async def on_discover(
        self,
        context: MiddlewareContext[Any],
        call_next: CallNext[Any, Any],
    ) -> Any:
        return await self._record_connection("server/discover", context, call_next)

    async def _record_connection(
        self,
        operation: str,
        context: MiddlewareContext[Any],
        call_next: CallNext[Any, Any],
    ) -> Any:
        try:
            result = await call_next(context)
        except Exception as exc:
            _capture_mcp_event(
                "mcp_request", operation=operation, context=context, ok=False, error_type=type(exc).__name__
            )
            raise

        if _runtime_config.boot_ready_callback is not None:
            with suppress(Exception):
                _runtime_config.boot_ready_callback()
        with suppress(Exception):
            client_name, client_version = _resolve_client_info(context)
            LOG.info(
                "mcp_session_initialized",
                mcp_client_name=client_name,
                mcp_client_version=client_version,
                session_id=_resolve_session_id(context),
                runtime_mode=_runtime_config.server_mode,
                transport=_runtime_config.transport,
            )
        _capture_mcp_event("mcp_request", operation=operation, context=context, ok=True)
        return result

    async def on_call_tool(
        self,
        context: MiddlewareContext[Any],
        call_next: CallNext[Any, Any],
    ) -> Any:
        tool_name = getattr(context.message, "name", None)
        start = time.perf_counter()
        drop_pending_attach()
        with perception_counters_scope() as counters:
            try:
                result = await call_next(context)
            except (Exception, asyncio.CancelledError) as exc:
                duration_ms = (time.perf_counter() - start) * 1000
                # Failed and cancelled calls produce no MCP content, so response_bytes is only emitted for results.
                with suppress(Exception, asyncio.CancelledError):
                    _capture_mcp_event(
                        "mcp_tool_call",
                        operation="tools/call",
                        context=context,
                        ok=False,
                        tool_name=tool_name,
                        error_type=type(exc).__name__,
                        duration_ms=duration_ms,
                        perception_counters=counters,
                    )
                raise

            duration_ms = (time.perf_counter() - start) * 1000
            response_bytes = sum(_content_text_bytes(content) for content in (getattr(result, "content", None) or []))
            with suppress(Exception):
                ok, error_type = _resolve_tool_call_outcome(result)
                _capture_mcp_event(
                    "mcp_tool_call",
                    operation="tools/call",
                    context=context,
                    ok=ok,
                    error_type=error_type,
                    tool_name=tool_name,
                    duration_ms=duration_ms,
                    response_bytes=response_bytes,
                    perception_counters=counters,
                )
            return result

    async def on_list_tools(
        self,
        context: MiddlewareContext[Any],
        call_next: CallNext[Any, Any],
    ) -> Any:
        try:
            result = await call_next(context)
        except Exception as exc:
            _capture_mcp_event(
                "mcp_request", operation="tools/list", context=context, ok=False, error_type=type(exc).__name__
            )
            raise

        _capture_mcp_event("mcp_request", operation="tools/list", context=context, ok=True)
        return result

    async def on_get_prompt(
        self,
        context: MiddlewareContext[Any],
        call_next: CallNext[Any, Any],
    ) -> Any:
        prompt_name = getattr(context.message, "name", None)
        try:
            result = await call_next(context)
        except Exception as exc:
            _capture_mcp_event(
                "mcp_request",
                operation="prompts/get",
                context=context,
                ok=False,
                prompt_name=prompt_name,
                error_type=type(exc).__name__,
            )
            raise

        _capture_mcp_event(
            "mcp_request",
            operation="prompts/get",
            context=context,
            ok=True,
            prompt_name=prompt_name,
        )
        return result

    async def on_list_prompts(
        self,
        context: MiddlewareContext[Any],
        call_next: CallNext[Any, Any],
    ) -> Any:
        try:
            result = await call_next(context)
        except Exception as exc:
            _capture_mcp_event(
                "mcp_request", operation="prompts/list", context=context, ok=False, error_type=type(exc).__name__
            )
            raise

        _capture_mcp_event("mcp_request", operation="prompts/list", context=context, ok=True)
        return result

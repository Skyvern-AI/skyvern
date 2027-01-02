"""FastAPI application factory for server installs."""

# The server-extra guard must run before FastAPI/Starlette imports.
# ruff: noqa: E402

import asyncio
import importlib.util
import uuid
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, AsyncGenerator, Awaitable, Callable

import structlog
from pydantic import ValidationError

from skyvern.exceptions import require_server_extra_modules

require_server_extra_modules("skyvern.forge.api_app", ("fastapi", "starlette", "starlette_context"))
from fastapi import Depends, FastAPI, Response, status
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from sqlalchemy.exc import DataError, OperationalError
from starlette.datastructures import MutableHeaders, QueryParams
from starlette.requests import ClientDisconnect, HTTPConnection, Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from starlette_context.middleware import RawContextMiddleware
from starlette_context.plugins.base import Plugin

from skyvern.cli.core.client import set_serves_api
from skyvern.config import _ensure_sqlite_dir, settings
from skyvern.cors import cors_middleware_kwargs
from skyvern.exceptions import SkyvernHTTPException
from skyvern.forge import app as forge_app
from skyvern.forge.forge_app_initializer import start_forge_app
from skyvern.forge.request_logging import RequestLoggingMiddleware, log_raw_request_exception
from skyvern.forge.sdk.api.llm.custom_llm_registry import load_custom_llm_configs_from_database
from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.core.security import assert_signing_key_usable
from skyvern.forge.sdk.core.skyvern_context import SkyvernContext
from skyvern.forge.sdk.db.exceptions import DatabaseConnectionUnavailableError, NotFoundError, is_connection_failure
from skyvern.forge.sdk.db.sqlite_schema import ensure_sqlite_schema
from skyvern.forge.sdk.ember.tracing_setup import ensure_tracing_initialized
from skyvern.forge.sdk.executor.background_task_executor import BackgroundTaskExecutor
from skyvern.forge.sdk.executor.factory import AsyncExecutorFactory
from skyvern.forge.sdk.executor.run_liveness import start_run_lease_tasks, stop_run_lease_tasks
from skyvern.forge.sdk.routes import internal_auth, internal_llms
from skyvern.forge.sdk.routes.google_oauth import google_oauth_router
from skyvern.forge.sdk.routes.google_sheets import google_sheets_router
from skyvern.forge.sdk.routes.microsoft_oauth import microsoft_oauth_router
from skyvern.forge.sdk.routes.routers import base_router, legacy_base_router, legacy_v2_router
from skyvern.forge.sdk.routes.sms_inbound import sms_inbound_router
from skyvern.forge.sdk.routes.twilio_integration import twilio_integration_router
from skyvern.forge.sdk.services import oauth_redirect_uri, org_auth_service
from skyvern.forge.sdk.services.browser_embeds import start_embed_sweep, stop_embed_sweep
from skyvern.forge.sdk.services.local_org_auth_token_service import (
    add_address_to_saved_api_key,
    ensure_local_api_key,
    ensure_local_org,
    fingerprint_token,
    regenerate_local_api_key,
)
from skyvern.forge.sdk.services.route_authorization import ROUTE_AUTHORIZATION_DEPENDENCY
from skyvern.services.cleanup_service import (
    start_cleanup_scheduler,
    start_temp_artifact_sweep,
    stop_cleanup_scheduler,
    stop_temp_artifact_sweep,
)
from skyvern.services.hosted_driver_sweep import start_hosted_driver_sweep, stop_hosted_driver_sweep
from skyvern.services.orphaned_run_reaper import reap_orphaned_runs_once
from skyvern.services.workflow_run_group_service import run_workflow_run_group_recovery_loop, stop_progress_consumers
from skyvern.services.workflow_schedule_service import (
    start_workflow_schedule_scheduler,
    stop_workflow_schedule_scheduler,
)
from skyvern.utils.frozen_module_inspect import prime_inspect_for_frozen_modules

LOG = structlog.get_logger()


SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


async def handle_skyvern_http_exception(request: Request, exc: SkyvernHTTPException) -> JSONResponse:
    content: dict[str, str | None] = {"detail": exc.message}
    if exc.error_code is not None:
        content["error_code"] = exc.error_code
    return JSONResponse(status_code=exc.status_code, content=content, headers=exc.headers)


async def db_unavailable_handler(
    request: Request, exc: OperationalError | DatabaseConnectionUnavailableError
) -> JSONResponse:
    if isinstance(exc, OperationalError):
        if not is_connection_failure(exc.orig):
            raise exc
        LOG.warning("Database unavailable", error_type=type(exc.orig).__name__, sqlstate=exc.orig.sqlstate)
    else:
        LOG.warning("Database unavailable", error_type=type(exc).__name__, operation=exc.operation)
    # A connection that drops while a commit is in flight may already have committed, so only a
    # safe method is told to retry; a write gets the 503 without the hint.
    headers = {"Retry-After": "1"} if request.method in SAFE_METHODS else None
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content={"error": "Database temporarily unavailable"},
        headers=headers,
    )


def register_db_unavailable_handlers(fastapi_app: FastAPI) -> None:
    """Both types mean the same outage: a read that exhausted its own reconnection attempts
    must answer like the raw driver error it replaced, not fall through to a 500."""
    for exc_type in (OperationalError, DatabaseConnectionUnavailableError):
        fastapi_app.add_exception_handler(exc_type, db_unavailable_handler)


async def invalid_data_handler(request: Request, exc: Exception) -> JSONResponse:
    """DataError means a value could not be represented in its target type (out-of-range
    integer, NUL byte in text), which is malformed input rather than a server fault.

    A backstop for request-body fields, which the param bounds and the query-string check
    cannot reach. `@db_operation` has already logged the traceback, so the failure stays
    visible; `str(exc)` is withheld because it carries the raw SQL.
    """
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        content={"detail": "A value in the request cannot be stored: out of range, or containing a NUL byte."},
    )


def register_invalid_data_handler(fastapi_app: FastAPI) -> None:
    fastapi_app.add_exception_handler(DataError, invalid_data_handler)


SECURITY_HEADERS = {
    # CSP is frame-ancestors-only: Swagger /docs pulls CDN assets that a broader policy would block.
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
}


def security_headers() -> dict[str, str]:
    if settings.STRICT_TRANSPORT_SECURITY:
        return {**SECURITY_HEADERS, "Strict-Transport-Security": settings.STRICT_TRANSPORT_SECURITY}
    return SECURITY_HEADERS


class SecurityHeadersMiddleware:
    """Pure ASGI (not BaseHTTPMiddleware) so streaming/SSE responses pass through unwrapped."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for key, value in security_headers().items():
                    # A route-set header (e.g. a stricter per-response CSP) must win over the default.
                    headers.setdefault(key, value)
            await send(message)

        await self.app(scope, receive, send_with_headers)


class RejectNulByteQueryMiddleware:
    """Postgres cannot store a NUL byte in text, so a `?search=%00` reaching a query raises
    a driver error instead of being rejected. No query param has a legitimate use for one,
    so refuse it here rather than validating every free-text param separately.

    Pure ASGI (not BaseHTTPMiddleware) so streaming responses pass through unwrapped.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        raw_query: bytes = scope.get("query_string", b"")
        # Cheap pre-check: a NUL can only arrive percent-encoded or, from a non-conforming
        # client, raw. Skip decoding the query string for the overwhelming majority.
        if b"%00" in raw_query.lower() or b"\x00" in raw_query:
            offending = next(
                (key for key, value in QueryParams(raw_query).multi_items() if "\x00" in key or "\x00" in value),
                None,
            )
            if offending is not None:
                response = JSONResponse(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    content={
                        "detail": [
                            {
                                "type": "string_contains_nul",
                                "loc": ["query", offending],
                                "msg": "Input should not contain a NUL byte",
                            }
                        ]
                    },
                )
                await response(scope, receive, send)
                return

        await self.app(scope, receive, send)


def add_credentialed_cors_middleware(fastapi_app: FastAPI) -> None:
    fastapi_app.add_middleware(
        CORSMiddleware,
        **cors_middleware_kwargs(
            settings.ALLOWED_ORIGINS,
            settings.ALLOWED_ORIGIN_REGEX,
            expose_headers=[
                "X-Next-Cursor",
                "Retry-After",
                "X-Has-More",
                "X-Total-Count",
                "X-Total-Count-Capped",
                "X-Evidence-Omitted-Count",
                "X-Schedule-Limit",
            ],
        ),
    )


def format_validation_errors(exc: ValidationError) -> str:
    """Format a Pydantic ValidationError into a human-readable string.

    Filters out uninformative path segments ('__root__', 'body') and joins
    multiple errors with '; '.
    """
    error_messages = []
    for error in exc.errors():
        loc = " -> ".join(str(part) for part in error["loc"] if part not in ("__root__", "body"))
        msg = error["msg"]
        if loc:
            error_messages.append(f"{loc}: {msg}")
        else:
            error_messages.append(msg)
    return (
        "; ".join(error_messages)
        if error_messages
        else "A validation error occurred. Please check your input and try again."
    )


def sanitize_request_validation_errors(exc: RequestValidationError) -> list[dict[str, Any]]:
    return [
        {
            "loc": error["loc"],
            "msg": error["msg"],
            "type": error["type"],
        }
        for error in exc.errors()
    ]


class ExecutionDatePlugin(Plugin):
    key = "execution_date"

    async def process_request(self, request: Request | HTTPConnection) -> datetime:
        return datetime.now()


def _schema_refs(node: object) -> set[str]:
    if isinstance(node, dict):
        ref = node.get("$ref")
        own = {ref.rsplit("/", 1)[-1]} if isinstance(ref, str) and ref.startswith("#/components/schemas/") else set()
        return own.union(*(_schema_refs(value) for value in node.values()))
    if isinstance(node, list):
        return set().union(*(_schema_refs(value) for value in node))
    return set()


def strip_internal_schema_properties(openapi_schema: dict) -> None:
    """Drop components and properties marked ``x-internal`` so they stay out of the public docs and the SDK."""
    schemas = openapi_schema.get("components", {}).get("schemas", {})
    referenced = _schema_refs(openapi_schema)
    for name in [name for name, schema in schemas.items() if schema.get("x-internal")]:
        del schemas[name]
    for schema in schemas.values():
        properties = schema.get("properties")
        if not properties:
            continue
        internal = [name for name, prop in properties.items() if isinstance(prop, dict) and prop.get("x-internal")]
        for name in internal:
            del properties[name]
        if internal and "required" in schema:
            schema["required"] = [name for name in schema["required"] if name not in internal]
    # A component only the dropped ones used would be a dangling public schema; one never referenced stays.
    while True:
        used = _schema_refs(openapi_schema)
        orphans = [name for name in schemas if name in referenced and name not in used]
        if not orphans:
            return
        for name in orphans:
            del schemas[name]


def custom_openapi(app: FastAPI) -> dict:
    if app.openapi_schema:
        return app.openapi_schema
    openapi_schema = get_openapi(
        title="Skyvern API",
        version="1.0.0",
        description="API for Skyvern",
        routes=app.routes,
    )
    openapi_schema["servers"] = [
        {"url": "https://api.skyvern.com", "x-fern-server-name": "Cloud"},
        {"url": "https://api-staging.skyvern.com", "x-fern-server-name": "Staging"},
        {"url": "http://localhost:8000", "x-fern-server-name": "Local"},
    ]
    strip_internal_schema_properties(openapi_schema)
    app.openapi_schema = openapi_schema
    return app.openapi_schema


async def get_openapi_document(request: Request) -> JSONResponse:
    return JSONResponse(request.app.openapi())


def register_agent_route_aliases(fastapi_app: FastAPI) -> None:
    """Expose every public ``/workflows`` route under ``/agents`` and hide the original from the schema.

    An *agent* is the product-facing name for a workflow — same entity, same ``wpid_`` identifier. To
    rebrand the public API surface to "agents" without breaking anyone, each in-schema ``/v1/...workflows...``
    route gets an identical ``/agents`` sibling (same handler, params, response models, and ``x-fern-*``
    metadata, so generated SDK method names are unchanged), and the original ``/workflows`` route is dropped
    from the OpenAPI schema via ``include_in_schema=False``. The original route keeps responding, so
    already-deployed SDKs, integrations, and the frontend continue to work unchanged.

    Idempotent: routes already authored directly as ``/agents`` (with their ``/workflows`` form already
    hidden) are skipped, as is any twin that already exists.
    """

    # Match the literal "workflows" path *segment* so substrings like "workflow_run_id" are left alone
    # and future compound paths that merely contain "workflows" aren't accidentally rewritten.
    def _to_agents_path(path: str) -> str:
        return "/".join("agents" if segment == "workflows" else segment for segment in path.split("/"))

    existing_routes = {
        (existing.path, frozenset(existing.methods or ()))
        for existing in fastapi_app.router.routes
        if isinstance(existing, APIRoute)
    }
    for route in list(fastapi_app.router.routes):
        if not isinstance(route, APIRoute) or not route.include_in_schema:
            continue
        agent_path = _to_agents_path(route.path)
        if agent_path == route.path:
            continue
        if (agent_path, frozenset(route.methods or ())) in existing_routes:
            continue
        fastapi_app.router.add_api_route(
            agent_path,
            route.endpoint,
            methods=list(route.methods or []),
            response_model=route.response_model,
            status_code=route.status_code,
            tags=route.tags,
            summary=route.summary,
            description=route.description,
            response_description=route.response_description,
            responses=route.responses,
            deprecated=route.deprecated,
            # Pin the twin to the original route's operationId (route.unique_id already resolves to the
            # explicit operation_id or FastAPI's generated one). Otherwise FastAPI would derive a fresh
            # operationId from the /agents path, renaming the operation for OpenAPI-generated clients.
            operation_id=route.operation_id or route.unique_id,
            dependencies=route.dependencies,
            response_class=route.response_class,
            # Intentionally NOT copying `name`: a duplicate route name would make url_path_for(name)
            # resolve to the hidden /workflows route. Let FastAPI auto-generate a distinct name.
            callbacks=route.callbacks,
            openapi_extra=route.openapi_extra,
            response_model_include=route.response_model_include,
            response_model_exclude=route.response_model_exclude,
            response_model_by_alias=route.response_model_by_alias,
            response_model_exclude_unset=route.response_model_exclude_unset,
            response_model_exclude_defaults=route.response_model_exclude_defaults,
            response_model_exclude_none=route.response_model_exclude_none,
            include_in_schema=True,
        )
        route.include_in_schema = False


async def _bootstrap_sqlite() -> None:
    """Auto-bootstrap SQLite on first server start.

    Creates tables, a local org, and an API key so that
    ``skyvern run server`` works out of the box with zero configuration.
    Idempotent: skips if the org already exists.
    """
    _ensure_sqlite_dir(settings.DATABASE_STRING)

    db = forge_app.DATABASE
    await ensure_sqlite_schema(db.engine)

    # Preserve an existing API key if it's a real value (not the skeleton default).
    # settings.SKYVERN_API_KEY already incorporates env vars and .env via pydantic-settings.
    existing_key = settings.SKYVERN_API_KEY if settings.SKYVERN_API_KEY != "PLACEHOLDER" else None

    if existing_key:
        preserved = await ensure_local_api_key(existing_key)
        if preserved is not None:
            api_key, org_id = preserved
            LOG.info(
                "Existing SKYVERN_API_KEY detected — preserving env value and syncing it into the local SQLite DB.",
                organization_id=org_id,
                api_key_fingerprint=fingerprint_token(api_key),
            )
            add_address_to_saved_api_key(api_key)
            return

        LOG.warning(
            "Existing SKYVERN_API_KEY could not be preserved for local SQLite bootstrap; generating a new local key.",
        )

    organization = await ensure_local_org()
    existing_token = await db.organizations.get_valid_org_auth_token(organization.organization_id, "api")
    if existing_token is not None:
        LOG.info("SQLite database already bootstrapped", organization_id=organization.organization_id)
        return

    api_key, org_id, backend_env, frontend_env = await regenerate_local_api_key()
    LOG.info(
        "SQLite bootstrap complete — local org and API key created",
        organization_id=org_id,
        api_key_fingerprint=fingerprint_token(api_key),
        env_file_written=backend_env,
    )


async def _recover_pending_retries() -> None:
    try:
        await AsyncExecutorFactory.get_executor().recover_pending_retries()
        LOG.info("Pending workflow retry recovery completed")
    except Exception:
        LOG.exception("Failed to recover pending workflow retries")


@asynccontextmanager
async def lifespan(fastapi_app: FastAPI) -> AsyncGenerator[None, Any]:
    """Lifespan context manager for FastAPI app startup and shutdown."""

    LOG.info("Server started")
    set_serves_api(True)
    oauth_redirect_uri.warn_removed_redirect_host_settings()

    # Initialize tracing eagerly so OTel spans (`@traced(...)`) ship from the
    # first request. Without this, the tracer provider is configured lazily on
    # first copilot-agent invocation, so any request that hits a non-copilot
    # path before then (e.g. workflow runs from the caching benchmark) records
    # no-op spans. Uvicorn's `--reload` resets module-level state on edits, so
    # the lazy path also fails after every code change in dev.
    ensure_tracing_initialized()

    # Auto-bootstrap SQLite database on first server start.
    # Re-raise on failure — a server with no tables/org/API key is
    # useless and would produce confusing 401s on every request.
    if settings.is_sqlite():
        await _bootstrap_sqlite()

    if forge_app.api_app_startup_event:
        LOG.info("Calling api app startup event")
        try:
            await forge_app.api_app_startup_event(fastapi_app)
        except Exception:
            LOG.exception("Failed to execute api app startup event")

    try:
        await load_custom_llm_configs_from_database(forge_app.DATABASE)
    except Exception:
        LOG.exception("Failed to load custom LLM configs")

    # Close browser sessions left active by a previous process
    try:
        await forge_app.PERSISTENT_SESSIONS_MANAGER.cleanup_stale_sessions()
    except Exception:
        LOG.exception("Failed to clean up stale browser sessions")

    # Reap idle/abandoned persistent sessions on a timer so their in-process Chromium +
    # record_video ffmpeg encoders don't leak (nothing else closes a session once it stops renewing).
    try:
        forge_app.PERSISTENT_SESSIONS_MANAGER.start_reaper()
    except Exception:
        LOG.exception("Failed to start persistent browser session reaper")

    # Start cleanup scheduler if enabled
    cleanup_task = start_cleanup_scheduler()
    if cleanup_task:
        LOG.info("Cleanup scheduler started")

    start_temp_artifact_sweep()
    start_hosted_driver_sweep()
    start_embed_sweep()

    workflow_schedule_task = start_workflow_schedule_scheduler()
    if workflow_schedule_task:
        LOG.info("Workflow schedule scheduler started")

    # Start MCP sub-application lifespan if mounted. Starlette Mount does NOT
    # forward lifespan events to sub-apps, so we must enter the MCP app's
    # lifespan here. This initializes the streamable-http session manager's
    # task group which is required for handling MCP requests.
    mcp_app = getattr(fastapi_app.state, "mcp_starlette_app", None)
    retry_recovery_task = asyncio.create_task(_recover_pending_retries(), name="workflow-retry-recovery")
    # Cloud runs this sweep from its own periodic task loop.
    group_recovery_task = (
        asyncio.create_task(run_workflow_run_group_recovery_loop(), name="workflow-run-group-recovery")
        if isinstance(AsyncExecutorFactory.get_executor(), BackgroundTaskExecutor)
        else None
    )
    # Only this process can run an Ember turn, so the hook is set here; a recovery process without it claims nothing.
    # Ember needs the server-only openai-agents package, so skyvern[local] skips this like it skips the Ember routes.
    check_back_task = None
    if settings.EMBER_RUN_GROUP_CHECK_BACKS_ENABLED and importlib.util.find_spec("agents") is not None:
        from skyvern.forge.sdk.ember.run_group_check_backs import (  # noqa: PLC0415
            register_check_back_consumer,
            run_check_back_delivery_loop,
        )

        register_check_back_consumer()
        if group_recovery_task is None:
            check_back_task = asyncio.create_task(run_check_back_delivery_loop(), name="run-group-check-back-delivery")
    if (
        isinstance(AsyncExecutorFactory.get_executor(), BackgroundTaskExecutor)
        and settings.RUN_HEARTBEAT_TIMEOUT_MINUTES > 0
    ):
        start_run_lease_tasks(reap_orphaned_runs_once)
    try:
        if mcp_app:
            async with mcp_app.lifespan(mcp_app):
                LOG.info("MCP remote server lifespan started")
                yield
            LOG.info("MCP remote server lifespan stopped")
        else:
            yield
    finally:
        retry_recovery_task.cancel()
        sweeps = [task for task in (group_recovery_task, check_back_task) if task is not None]
        for task in sweeps:
            task.cancel()
        await asyncio.gather(retry_recovery_task, *sweeps, return_exceptions=True)
        await stop_progress_consumers()
        await stop_run_lease_tasks()
        # The initial pass starts the periodic sweep even when cancelled; stop it so the loop can drain.
        await AsyncExecutorFactory.get_executor().stop_retry_recovery()

    # Stop cleanup scheduler
    await stop_workflow_schedule_scheduler()
    await stop_cleanup_scheduler()
    await stop_temp_artifact_sweep()
    await stop_embed_sweep()
    await stop_hosted_driver_sweep()

    if forge_app.api_app_shutdown_event:
        LOG.info("Calling api app shutdown event")
        try:
            await forge_app.api_app_shutdown_event()
        except Exception:
            LOG.exception("Failed to execute api app shutdown event")
    set_serves_api(False)
    LOG.info("Server shutting down")


def create_api_app() -> FastAPI:
    """
    Start the agent server.
    """
    # CRITICAL: Initialize OTEL FIRST, before any other code runs.
    # This must happen before start_forge_app() because that function
    # creates database connections. If we don't instrument the libraries
    # first, the DB spans won't be children of the HTTP request spans.
    # NOTE: The cloud import is lazy (not at module level) to avoid triggering
    # cloud/__init__.py side effects when skyvern is used in embedded mode.
    otel_setup_cls: Any = None
    if settings.OTEL_ENABLED:
        try:
            from cloud.observability.otel_setup import OTELSetup  # noqa: PLC0415

            otel_setup_cls = OTELSetup
        except ImportError:
            pass
    if otel_setup_cls is not None:
        try:
            otel = otel_setup_cls.get_instance()
            otel.initialize_tracer_provider()
            LOG.info("OTEL tracer provider initialized before forge app creation")
        except Exception as e:
            LOG.warning("Failed to initialize OTEL tracer provider early", error=str(e))

    forge_app_instance = start_forge_app(load_api_modules=True)

    assert_signing_key_usable()
    fastapi_app = FastAPI(
        lifespan=lifespan,
        docs_url="/docs" if settings.API_DOCS_ENABLED else None,
        redoc_url="/redoc" if settings.API_DOCS_ENABLED else None,
        openapi_url="/openapi.json" if settings.API_DOCS_ENABLED else None,
    )

    add_credentialed_cors_middleware(fastapi_app)

    fastapi_app.include_router(base_router, prefix="/v1")
    fastapi_app.include_router(legacy_base_router, prefix="/api/v1")
    fastapi_app.include_router(legacy_v2_router, prefix="/api/v2")
    # Google OAuth is mounted on both the canonical ``/v1`` (matches base_router)
    # and the legacy ``/api/v1`` (matches legacy_base_router) — same dual-prefix
    # pattern as internal_auth below. Both registrations are intentional; do not
    # remove either as a "duplicate". ``include_in_schema=False`` keeps the OAuth
    # endpoints out of the public OpenAPI/Swagger surface — they're consumed by
    # the frontend, not by SDK users.
    fastapi_app.include_router(
        google_oauth_router, prefix="/v1/google", include_in_schema=False, dependencies=[ROUTE_AUTHORIZATION_DEPENDENCY]
    )
    fastapi_app.include_router(
        google_oauth_router,
        prefix="/api/v1/google",
        include_in_schema=False,
        dependencies=[ROUTE_AUTHORIZATION_DEPENDENCY],
    )
    fastapi_app.include_router(
        microsoft_oauth_router,
        prefix="/v1/microsoft",
        include_in_schema=False,
        dependencies=[ROUTE_AUTHORIZATION_DEPENDENCY],
    )
    fastapi_app.include_router(
        microsoft_oauth_router,
        prefix="/api/v1/microsoft",
        include_in_schema=False,
        dependencies=[ROUTE_AUTHORIZATION_DEPENDENCY],
    )
    fastapi_app.include_router(
        google_sheets_router,
        prefix="/v1/google/sheets",
        include_in_schema=False,
        dependencies=[ROUTE_AUTHORIZATION_DEPENDENCY],
    )
    fastapi_app.include_router(
        google_sheets_router,
        prefix="/api/v1/google/sheets",
        include_in_schema=False,
        dependencies=[ROUTE_AUTHORIZATION_DEPENDENCY],
    )
    # Inbound SMS uses secret-URL and signature authentication. Only the canonical
    # organization-scoped integration routes appear in the public schema.
    fastapi_app.include_router(
        sms_inbound_router, prefix="/v1/sms", include_in_schema=False, dependencies=[ROUTE_AUTHORIZATION_DEPENDENCY]
    )
    fastapi_app.include_router(
        sms_inbound_router, prefix="/api/v1/sms", include_in_schema=False, dependencies=[ROUTE_AUTHORIZATION_DEPENDENCY]
    )
    fastapi_app.include_router(
        twilio_integration_router,
        prefix="/v1/integrations/twilio",
        dependencies=[ROUTE_AUTHORIZATION_DEPENDENCY],
    )
    fastapi_app.include_router(
        twilio_integration_router,
        prefix="/api/v1/integrations/twilio",
        include_in_schema=False,
        dependencies=[ROUTE_AUTHORIZATION_DEPENDENCY],
    )

    # local dev endpoints
    if settings.ENV == "local":
        fastapi_app.include_router(internal_auth.router, prefix="/v1", dependencies=[ROUTE_AUTHORIZATION_DEPENDENCY])
        fastapi_app.include_router(
            internal_auth.router, prefix="/api/v1", dependencies=[ROUTE_AUTHORIZATION_DEPENDENCY]
        )
        fastapi_app.include_router(
            internal_auth.router, prefix="/api/v2", dependencies=[ROUTE_AUTHORIZATION_DEPENDENCY]
        )
        fastapi_app.include_router(internal_llms.router, prefix="/v1", dependencies=[ROUTE_AUTHORIZATION_DEPENDENCY])
        fastapi_app.include_router(
            internal_llms.router, prefix="/api/v1", dependencies=[ROUTE_AUTHORIZATION_DEPENDENCY]
        )
        fastapi_app.include_router(
            internal_llms.router, prefix="/api/v2", dependencies=[ROUTE_AUTHORIZATION_DEPENDENCY]
        )

    # Mirror the public /workflows surface to /agents (and hide the /workflows form from the schema).
    register_agent_route_aliases(fastapi_app)

    fastapi_app.openapi = lambda: custom_openapi(fastapi_app)
    if not settings.API_DOCS_ENABLED:
        fastapi_app.add_api_route(
            "/openapi.json",
            get_openapi_document,
            methods=["GET"],
            include_in_schema=False,
            dependencies=[ROUTE_AUTHORIZATION_DEPENDENCY, Depends(org_auth_service.get_current_org)],
        )

    fastapi_app.add_middleware(
        RawContextMiddleware,
        plugins=(
            # TODO (suchintan): We should set these up
            ExecutionDatePlugin(),
            # RequestIdPlugin(),
            # UserAgentPlugin(),
        ),
    )

    @fastapi_app.exception_handler(NotFoundError)
    async def handle_not_found_error(request: Request, exc: NotFoundError) -> Response:
        return Response(status_code=status.HTTP_404_NOT_FOUND)

    fastapi_app.add_exception_handler(SkyvernHTTPException, handle_skyvern_http_exception)

    register_db_unavailable_handlers(fastapi_app)

    register_invalid_data_handler(fastapi_app)

    @fastapi_app.exception_handler(ValidationError)
    async def handle_pydantic_validation_error(request: Request, exc: ValidationError) -> JSONResponse:
        detail = format_validation_errors(exc)
        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content={"detail": detail},
        )

    @fastapi_app.exception_handler(RequestValidationError)
    async def handle_request_validation_error(request: Request, exc: RequestValidationError) -> Response:
        path = request.url.path.rstrip("/")
        if path == "/api/v1/users/me/onboarding":
            # Both validation messages and unknown field names can contain reported contact details.
            return JSONResponse(status_code=422, content={"detail": "invalid_onboarding_data"})
        sensitive_prefixes = (
            "/v1/credentials",
            "/api/v1/credentials",
            "/v1/employees",
            "/api/v1/employees",
            "/v1/employee-questions",
            "/api/v1/employee-questions",
            "/v1/browser_sessions/external",
            "/v1/triggers",
            "/api/v1/triggers",
            "/api/v1/integrations/actions",
            "/v1/integrations/mcp-servers",
            "/api/v1/integrations/mcp-servers",
        )
        sensitive_paths = (
            "/v1/agent_feedback",
            "/v1/webhooks/headers",
            "/v1/workflow/copilot/chat-post",
            "/v1/ember/chat-post",
            "/v1/workflow/copilot/credential-response",
            "/v1/ember/credential-response",
        )
        if path not in sensitive_paths and not any(
            path == prefix or path.startswith(f"{prefix}/") for prefix in sensitive_prefixes
        ):
            return await request_validation_exception_handler(request, exc)

        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content={"detail": sanitize_request_validation_errors(exc)},
        )

    @fastapi_app.exception_handler(ClientDisconnect)
    async def handle_client_disconnect(request: Request, exc: ClientDisconnect) -> Response:
        # Client closed the connection mid-request (e.g. while a route reads the body).
        # There is no one to respond to, so return a quiet 499 instead of letting it
        # fall through to the 500 handler and pollute error tracking.
        return Response(status_code=499)

    @fastapi_app.exception_handler(Exception)
    async def unexpected_exception(request: Request, exc: Exception) -> JSONResponse:
        LOG.exception("Unexpected error in agent server.", exc_info=exc)
        # Base-Exception handlers run inside Starlette's ServerErrorMiddleware, which sits
        # outside SecurityHeadersMiddleware, so stamp the framing headers here too.
        # Exception class only: str(exc) can carry raw SQL, bind params, or internal paths.
        response = JSONResponse(
            status_code=500,
            content={"error": f"Unexpected error: {type(exc).__name__}"},
            headers=security_headers(),
        )
        log_raw_request_exception(response.status_code)
        return response

    @fastapi_app.middleware("http")
    async def request_middleware(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        curr_ctx = skyvern_context.current()
        if not curr_ctx:
            request_id = str(uuid.uuid4())
            skyvern_context.set(SkyvernContext(request_id=request_id))
        elif not curr_ctx.request_id:
            curr_ctx.request_id = str(uuid.uuid4())

        try:
            return await call_next(request)
        finally:
            skyvern_context.reset()

    if forge_app_instance.setup_api_app:
        forge_app_instance.setup_api_app(fastapi_app)

    # Inside RequestLoggingMiddleware (added next, so outside this one) to keep the
    # rejections it short-circuits visible in request logs.
    fastapi_app.add_middleware(RejectNulByteQueryMiddleware)

    # Register after extensions so it stays outside cloud BaseHTTPMiddleware
    # layers, whose child tasks do not propagate request ContextVars upstream.
    fastapi_app.add_middleware(RequestLoggingMiddleware)

    # Added last so it is outermost: stamps every response, including CORS
    # preflights short-circuited by the cloud middleware registered above.
    fastapi_app.add_middleware(SecurityHeadersMiddleware)

    prime_inspect_for_frozen_modules()
    return fastapi_app

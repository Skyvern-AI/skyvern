"""
Provides WS endpoints for live views of a browser.

A live view is created on the basis of one of these database entities:
  - task (run)
  - workflow run
  - browser session

A browser session always streams its browser over CDP screencast. A run invoked without a browser
session streams the frames its worker publishes, or screencasts in-process when this deployment
drives the browser itself.
"""

import asyncio
import base64
import time
from collections.abc import Awaitable, Callable
from datetime import datetime

import structlog
from fastapi import HTTPException, WebSocket, WebSocketDisconnect
from pydantic import ValidationError
from websockets.exceptions import ConnectionClosedError, ConnectionClosedOK

from skyvern.config import settings
from skyvern.forge import app
from skyvern.forge.sdk.routes.routers import base_router, legacy_base_router
from skyvern.forge.sdk.routes.streaming.auth import (
    browser_embed_open,
    browser_embed_pass,
    credentials_from_websocket,
    folder_access_denied,
    organization_from_embed_token,
)
from skyvern.forge.sdk.routes.streaming.cdp_input import (
    _reauthorize_stream_periodically,
    _stream_reauthorization_applies,
)
from skyvern.forge.sdk.routes.streaming.client_disconnect import watch_for_client_disconnect
from skyvern.forge.sdk.routes.streaming.run_stream_outcome import RunStreamConnection, RunStreamOutcome
from skyvern.forge.sdk.routes.streaming.screencast import (
    release_browser_state,
    start_screencast_loop,
    wait_for_browser_state,
)
from skyvern.forge.sdk.schemas.persistent_browser_sessions import PersistentBrowserSessionStatus, is_final_status
from skyvern.forge.sdk.schemas.tasks import TaskStatus
from skyvern.forge.sdk.services.org_auth_service import get_current_org
from skyvern.forge.sdk.services.request_principal import RequestPrincipal, get_request_principal
from skyvern.forge.sdk.services.stream_embed_token import EmbedPermission
from skyvern.forge.sdk.workflow.models.workflow import WorkflowRunStatus
from skyvern.webeye.cdp_frame_publisher import stream_key_for_task, stream_key_for_workflow_run

LOG = structlog.get_logger()
STREAMING_TIMEOUT = 300
STATUS_RECHECK_SECONDS = 2
# JPEG frames are a low-rate video stream (about 2 fps), so the viewer polls fast enough to show each one,
# re-reading the run's status every VIDEO_POLLS_PER_STATUS polls.
VIDEO_POLL_SECONDS = 0.5
VIDEO_POLLS_PER_STATUS = 4
_JPEG_SIGNATURE = b"\xff\xd8\xff"
WAIT_FOR_RUNNING_TIMEOUT = 120


async def _run_stream_view_allowed(principal: RequestPrincipal | None, workflow_run_id: str) -> bool:
    try:
        await app.AGENT_FUNCTION.enforce_run_stream_view(principal, workflow_run_id)
    except (HTTPException, PermissionError):
        return False
    return True


async def _run_screencast_with_reauthorization(
    screencast: Awaitable[object], reauthorization_task: asyncio.Task[None]
) -> None:
    stream_task = asyncio.ensure_future(screencast)
    try:
        done, _ = await asyncio.wait({stream_task, reauthorization_task}, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        stream_task.cancel()
        reauthorization_task.cancel()
        await asyncio.gather(stream_task, reauthorization_task, return_exceptions=True)


@legacy_base_router.websocket("/stream/tasks/{task_id}")
async def task_stream(
    websocket: WebSocket,
    task_id: str,
) -> None:
    credentials = credentials_from_websocket(websocket)
    try:
        await websocket.accept(subprotocol=credentials.subprotocol)
        if not credentials.authorization and not credentials.apikey:
            await websocket.send_text("No valid credential provided")
            return
    except ConnectionClosedOK:
        LOG.info("ConnectionClosedOK error. Streaming won't start")
        return

    try:
        organization = await get_current_org(x_api_key=credentials.apikey, authorization=credentials.authorization)
        organization_id = organization.organization_id
    except Exception:
        LOG.exception("Error while getting organization", task_id=task_id)
        try:
            await websocket.send_text("Invalid credential provided")
        except ConnectionClosedOK:
            LOG.info("ConnectionClosedOK error while sending invalid credential message")
        return

    if await folder_access_denied(websocket, "workflow_run.read", {"task_id": task_id}):
        return
    LOG.info("Started task streaming", task_id=task_id, organization_id=organization_id)

    principal = get_request_principal()
    reauthorization_task: asyncio.Task[None] | None = None
    try:
        if await _stream_reauthorization_applies(principal, organization_id):

            async def reauthorize() -> bool:
                task = await app.DATABASE.tasks.get_task(task_id=task_id, organization_id=organization_id)
                session = await app.DATABASE.browser_sessions.get_persistent_browser_session_by_runnable_id(
                    task_id, organization_id=organization_id
                )
                allowed = await app.AGENT_FUNCTION.reauthorize_workflow_run_stream(
                    principal,
                    organization_id,
                    (task and task.workflow_run_id) or task_id,
                    "stream.connect",
                    folder_action="workflow_run.read",
                    check_membership=True,
                    browser_session_id=session.persistent_browser_session_id if session else None,
                )
                if allowed and task and task.workflow_run_id:
                    return await _run_stream_view_allowed(principal, task.workflow_run_id)
                return allowed

            reauthorization_task = asyncio.create_task(
                _reauthorize_stream_periodically(
                    websocket,
                    reauthorize,
                    {"task_id": task_id},
                    interval=settings.MESSAGE_SCREENSHOT_STREAM_RECHECK_SECONDS,
                )
            )
    except Exception:
        LOG.warning("Task stream authorization lookup failed", task_id=task_id, exc_info=True)
        await websocket.close(code=1011, reason="authorization-temporarily-unavailable")
        return

    # A run streams the frames its own worker publishes (``CDPFramePublisher``), which reaches a
    # browser this process does not hold — including an externally hosted one. Only a deployment
    # that drives the browser in-process screencasts it directly.
    if settings.BROWSER_STREAMING_MODE == "cdp":
        screencast = _local_screencast_for_task(websocket, task_id, organization_id)
        if reauthorization_task is None:
            await screencast
        else:
            await _run_screencast_with_reauthorization(screencast, reauthorization_task)
        return

    # timestamp last time when streaming activity happens
    last_activity_timestamp = datetime.utcnow()

    connection = RunStreamConnection(organization_id=organization_id, viewer_reconnects=False, task_id=task_id)
    disconnected = watch_for_client_disconnect(websocket)
    try:
        while True:
            if disconnected.done():
                LOG.info("Client disconnected. Closing connection", task_id=task_id, organization_id=organization_id)
                connection.end("viewer_left")
                return

            task = await app.DATABASE.tasks.get_task(task_id=task_id, organization_id=organization_id)
            if not task:
                LOG.info("Task not found. Closing connection", task_id=task_id, organization_id=organization_id)
                connection.end("run_not_found")
                await _send_to_viewer(
                    websocket,
                    {
                        "task_id": task_id,
                        "status": "not_found",
                    },
                )
                return
            connection.observe_run(
                status=task.status,
                is_final=task.status.is_final(),
                browser_session_id=task.browser_session_id,
                workflow_run_id=task.workflow_run_id,
            )
            if task.status.is_final():
                LOG.info(
                    "Task is in a final state. Closing connection",
                    task_status=task.status,
                    task_id=task_id,
                    organization_id=organization_id,
                )
                connection.end("run_finished")
                await _send_to_viewer(
                    websocket,
                    {
                        "task_id": task_id,
                        "status": task.status,
                    },
                )
                return
            # if no activity for 5 minutes, close the connection
            if (datetime.utcnow() - last_activity_timestamp).total_seconds() > STREAMING_TIMEOUT:
                LOG.info(
                    "No activity for 5 minutes. Closing connection", task_id=task_id, organization_id=organization_id
                )
                connection.end("no_frame_timeout")
                await _send_to_viewer(
                    websocket,
                    {
                        "task_id": task_id,
                        "status": "timeout",
                    },
                )
                return

            if task.status == TaskStatus.running:
                file_name = stream_key_for_task(task_id)
                if task.workflow_run_id:
                    file_name = stream_key_for_workflow_run(task.workflow_run_id)
                await app.AGENT_FUNCTION.mark_streaming_viewer_active(organization_id, file_name)
                screenshot = await app.STORAGE.get_streaming_file(organization_id, file_name)
                if screenshot:
                    encoded_screenshot = base64.b64encode(screenshot).decode("utf-8")
                    await _send_to_viewer(
                        websocket,
                        {
                            "task_id": task_id,
                            "status": task.status,
                            "screenshot": encoded_screenshot,
                        },
                    )
                    connection.frame_sent()
                    last_activity_timestamp = datetime.utcnow()
            await asyncio.sleep(2)

    except ValidationError as e:
        connection.end("run_unreadable")
        await websocket.send_text(f"Invalid data: {e}")
    except WebSocketDisconnect:
        connection.end("viewer_left")
        LOG.info("WebSocket connection closed", task_id=task_id, organization_id=organization_id)
    except ConnectionClosedOK:
        connection.end("viewer_left")
        LOG.info("ConnectionClosedOK error while streaming", task_id=task_id, organization_id=organization_id)
        return
    except ConnectionClosedError:
        connection.end("viewer_left")
        LOG.warning(
            "ConnectionClosedError while streaming (client likely disconnected)",
            task_id=task_id,
            organization_id=organization_id,
        )
        return
    except Exception:
        connection.end("stream_error")
        LOG.warning("Error while streaming", task_id=task_id, organization_id=organization_id, exc_info=True)
        return
    finally:
        disconnected.cancel()
        if reauthorization_task is not None:
            reauthorization_task.cancel()
            await asyncio.gather(reauthorization_task, return_exceptions=True)
        await connection.finish()
    LOG.info("WebSocket connection closed successfully", task_id=task_id, organization_id=organization_id)
    return


@legacy_base_router.websocket("/stream/workflow_runs/{workflow_run_id}")
async def workflow_run_streaming(
    websocket: WebSocket,
    workflow_run_id: str,
) -> None:
    credentials = credentials_from_websocket(websocket)
    try:
        await websocket.accept(subprotocol=credentials.subprotocol)
        if not credentials.authorization and not credentials.apikey:
            await websocket.send_text("No valid credential provided")
            return
    except ConnectionClosedOK:
        LOG.info("WofklowRun Streaming: ConnectionClosedOK error. Streaming won't start")
        return

    try:
        organization = await get_current_org(x_api_key=credentials.apikey, authorization=credentials.authorization)
        organization_id = organization.organization_id
    except HTTPException:
        LOG.warning(
            "WofklowRun Streaming: Error while getting organization",
            workflow_run_id=workflow_run_id,
        )
        try:
            await websocket.send_text("Invalid credential provided")
        except ConnectionClosedOK:
            LOG.info("WofklowRun Streaming: ConnectionClosedOK error while sending invalid credential message")
        return

    if await folder_access_denied(websocket, "workflow_run.read", {"workflow_run_id": workflow_run_id}):
        return
    LOG.info(
        "WofklowRun Streaming: Started workflow run streaming",
        workflow_run_id=workflow_run_id,
        organization_id=organization_id,
    )

    principal = get_request_principal()
    reauthorization_task: asyncio.Task[None] | None = None
    try:
        if await _stream_reauthorization_applies(principal, organization_id):

            async def reauthorize() -> bool:
                if principal is not None and principal.api_key_access_mode == "scoped":
                    allowed = await app.AGENT_FUNCTION.reauthorize_workflow_run_stream(
                        principal,
                        organization_id,
                        workflow_run_id,
                        "stream.connect",
                        folder_action="workflow_run.read",
                    )
                else:
                    allowed = await app.AGENT_FUNCTION.reauthorize_workflow_run_stream(
                        principal, organization_id, workflow_run_id, "workflow_run.read", check_membership=True
                    )
                return allowed and await _run_stream_view_allowed(principal, workflow_run_id)

            reauthorization_task = asyncio.create_task(
                _reauthorize_stream_periodically(
                    websocket,
                    reauthorize,
                    {"workflow_run_id": workflow_run_id},
                    interval=settings.MESSAGE_SCREENSHOT_STREAM_RECHECK_SECONDS,
                )
            )
    except Exception:
        LOG.warning("Workflow stream authorization lookup failed", workflow_run_id=workflow_run_id, exc_info=True)
        await websocket.close(code=1011, reason="authorization-temporarily-unavailable")
        return

    if settings.BROWSER_STREAMING_MODE == "cdp":
        screencast = _local_screencast_for_workflow_run(websocket, workflow_run_id, organization_id)
        if reauthorization_task is None:
            await screencast
        else:
            await _run_screencast_with_reauthorization(screencast, reauthorization_task)
        return

    # timestamp last time when streaming activity happens
    last_activity_timestamp = datetime.utcnow()

    connection = RunStreamConnection(
        organization_id=organization_id, viewer_reconnects=True, workflow_run_id=workflow_run_id
    )
    disconnected = watch_for_client_disconnect(websocket)
    polls_since_status = VIDEO_POLLS_PER_STATUS
    frame_format = "png"
    last_sent: bytes | None = None
    sent_jpeg = False
    try:
        while True:
            if disconnected.done():
                LOG.info(
                    "WofklowRun Streaming: Client disconnected. Closing connection",
                    workflow_run_id=workflow_run_id,
                    organization_id=organization_id,
                )
                connection.end("viewer_left")
                return

            if not sent_jpeg or polls_since_status >= VIDEO_POLLS_PER_STATUS:
                polls_since_status = 0
                workflow_run = await app.DATABASE.workflow_runs.get_workflow_run(
                    workflow_run_id=workflow_run_id,
                    organization_id=organization_id,
                )
                if not workflow_run or workflow_run.organization_id != organization_id:
                    LOG.info(
                        "WofklowRun Streaming: Workflow not found",
                        workflow_run_id=workflow_run_id,
                        organization_id=organization_id,
                    )
                    connection.end("run_not_found")
                    await _send_to_viewer(
                        websocket,
                        {
                            "workflow_run_id": workflow_run_id,
                            "status": "not_found",
                        },
                    )
                    return
                connection.observe_run(
                    status=workflow_run.status,
                    is_final=workflow_run.status.is_final(),
                    browser_session_id=workflow_run.browser_session_id,
                )
                if workflow_run.status.is_final():
                    LOG.info(
                        "Workflow run is in a final state. Closing connection",
                        workflow_run_status=workflow_run.status,
                        workflow_run_id=workflow_run_id,
                        organization_id=organization_id,
                    )
                    connection.end("run_finished")
                    await _send_to_viewer(
                        websocket,
                        {
                            "workflow_run_id": workflow_run_id,
                            "status": workflow_run.status,
                        },
                    )
                    return
                # if no activity for 5 minutes, close the connection
                if (datetime.utcnow() - last_activity_timestamp).total_seconds() > STREAMING_TIMEOUT:
                    LOG.info(
                        "WofklowRun Streaming: No activity for 5 minutes. Closing connection",
                        workflow_run_id=workflow_run_id,
                        organization_id=organization_id,
                    )
                    connection.end("no_frame_timeout")
                    await _send_to_viewer(
                        websocket,
                        {
                            "workflow_run_id": workflow_run_id,
                            "status": "timeout",
                        },
                    )
                    return

            if workflow_run.status in (WorkflowRunStatus.running, WorkflowRunStatus.paused):
                file_name = stream_key_for_workflow_run(workflow_run_id)
                # The presence key outlives several polls, so video mode marks it only on status polls.
                if polls_since_status == 0:
                    await app.AGENT_FUNCTION.mark_streaming_viewer_active(organization_id, file_name)
                screenshot = await app.STORAGE.get_streaming_file(organization_id, file_name)
                if screenshot and sent_jpeg and screenshot == last_sent:
                    last_activity_timestamp = datetime.utcnow()
                elif screenshot:
                    last_sent = screenshot
                    frame_format = "jpeg" if screenshot.startswith(_JPEG_SIGNATURE) else "png"
                    sent_jpeg = sent_jpeg or frame_format == "jpeg"
                    message = {
                        "workflow_run_id": workflow_run_id,
                        "status": workflow_run.status,
                        "screenshot": base64.b64encode(screenshot).decode("utf-8"),
                    }
                    # The viewer keeps the last format it was told, so once a JPEG went out every frame names its own.
                    if sent_jpeg:
                        message["format"] = frame_format
                    await _send_to_viewer(websocket, message)
                    connection.frame_sent()
                    last_activity_timestamp = datetime.utcnow()
            polls_since_status += 1
            await asyncio.sleep(VIDEO_POLL_SECONDS if sent_jpeg else STATUS_RECHECK_SECONDS)

    except ValidationError as e:
        connection.end("run_unreadable")
        await websocket.send_text(f"Invalid data: {e}")
    except WebSocketDisconnect:
        connection.end("viewer_left")
        LOG.info(
            "WofklowRun Streaming: WebSocket connection closed",
            workflow_run_id=workflow_run_id,
            organization_id=organization_id,
        )
    except ConnectionClosedOK:
        connection.end("viewer_left")
        LOG.info(
            "WofklowRun Streaming: ConnectionClosedOK error while streaming",
            workflow_run_id=workflow_run_id,
            organization_id=organization_id,
        )
        return
    except ConnectionClosedError:
        connection.end("viewer_left")
        LOG.warning(
            "WofklowRun Streaming: ConnectionClosedError while streaming (client likely disconnected)",
            workflow_run_id=workflow_run_id,
            organization_id=organization_id,
        )
        return
    except Exception:
        connection.end("stream_error")
        LOG.warning(
            "WofklowRun Streaming: Error while streaming",
            workflow_run_id=workflow_run_id,
            organization_id=organization_id,
            exc_info=True,
        )
        return
    finally:
        disconnected.cancel()
        if reauthorization_task is not None:
            reauthorization_task.cancel()
            await asyncio.gather(reauthorization_task, return_exceptions=True)
        await connection.finish()
    LOG.info(
        "WofklowRun Streaming: WebSocket connection closed successfully",
        workflow_run_id=workflow_run_id,
        organization_id=organization_id,
    )
    return


@base_router.websocket("/stream/browser_sessions/{browser_session_id}")
async def browser_session_streaming(
    websocket: WebSocket,
    browser_session_id: str,
) -> None:
    credentials = credentials_from_websocket(websocket)
    try:
        await websocket.accept(subprotocol=credentials.subprotocol)
        if not credentials.authorization and not credentials.apikey and not credentials.embed_token:
            await websocket.send_text("No valid credential provided")
            await websocket.close()
            return
    except ConnectionClosedOK:
        LOG.info("BrowserSession Streaming: ConnectionClosedOK error. Streaming won't start")
        return

    stored = browser_embed_pass(credentials, browser_session_id)
    if stored is not None:
        if not await browser_embed_open(stored):
            await websocket.close(code=4403, reason="browser-session-access-denied")
            return
        organization_id = stored.organization_id
    elif credentials.embed_token:
        embed_organization_id = None
        if not credentials.authorization and not credentials.apikey:
            embed_organization_id = await organization_from_embed_token(
                credentials.embed_token,
                browser_session_id=browser_session_id,
                required_permission=EmbedPermission.view,
            )
        if embed_organization_id is None:
            await websocket.close(code=1002)
            return
        organization_id = embed_organization_id
    else:
        try:
            organization = await get_current_org(x_api_key=credentials.apikey, authorization=credentials.authorization)
            organization_id = organization.organization_id
        except Exception:
            LOG.exception("Error while getting organization", browser_session_id=browser_session_id)
            try:
                await websocket.send_text("Invalid credential provided")
            except ConnectionClosedOK:
                LOG.info("BrowserSession Streaming: ConnectionClosedOK error while sending invalid credential message")
            return

    if stored is None and await folder_access_denied(
        websocket, "workflow_run.read", {"browser_session_id": browser_session_id}
    ):
        return
    LOG.info(
        "BrowserSession Streaming: Started",
        browser_session_id=browser_session_id,
        organization_id=organization_id,
    )

    principal = get_request_principal()
    try:
        required = stored is not None or await _stream_reauthorization_applies(principal, organization_id)
    except Exception:
        LOG.warning("Browser-session stream authorization lookup failed", exc_info=True)
        await websocket.close(code=1011, reason="authorization-temporarily-unavailable")
        return
    if not required:
        await _local_screencast_for_browser_session(websocket, browser_session_id, organization_id)
        return

    async def reauthorize() -> bool:
        if stored is not None:
            return await browser_embed_open(stored)
        return await app.AGENT_FUNCTION.reauthorize_browser_session_stream(
            principal,
            organization_id,
            browser_session_id,
            action="stream.connect",
            folder_action="workflow_run.read",
            check_membership=True,
        )

    reauthorization_task = asyncio.create_task(
        _reauthorize_stream_periodically(
            websocket,
            reauthorize,
            {"browser_session_id": browser_session_id},
            interval=None if stored is not None else settings.MESSAGE_SCREENSHOT_STREAM_RECHECK_SECONDS,
        )
    )
    await _run_screencast_with_reauthorization(
        _local_screencast_for_browser_session(websocket, browser_session_id, organization_id), reauthorization_task
    )


# uvicorn and Starlette report a send after the viewer closed as a RuntimeError, not a disconnect.
_SEND_AFTER_CLOSE_MARKERS = ("after sending 'websocket.close'", "once a close message has been sent")


async def _send_to_viewer(websocket: WebSocket, payload: dict) -> None:
    try:
        await websocket.send_json(payload)
    except RuntimeError as e:
        if any(marker in str(e) for marker in _SEND_AFTER_CLOSE_MARKERS):
            raise WebSocketDisconnect(code=1006) from e
        raise


async def _send_status(websocket: WebSocket, id_key: str, entity_id: str, status: str) -> None:
    await websocket.send_json({id_key: entity_id, "status": status})


async def _run_local_screencast(
    websocket: WebSocket,
    entity_id: str,
    entity_type: str,
    wait_for_running: Callable[[], Awaitable[str | None]],
    check_finalized: Callable[[], Awaitable[bool]],
    get_current_status: Callable[[], Awaitable[str | None]],
    # Required: a browser this process does not own is reachable only through the session that
    # holds it, and that lookup is organization-scoped. Defaulting this made the remote path
    # silently unreachable for whichever caller forgot to pass it.
    organization_id: str,
    get_workflow_run_id: Callable[[], str | None] | None = None,
    # Only a browser session's stream reports an outcome here, so the endings below are in its terms.
    live_stream: RunStreamConnection | None = None,
) -> None:
    id_key = f"{entity_type}_id"
    browser_state = None

    def ended(outcome: RunStreamOutcome) -> None:
        if live_stream is not None:
            live_stream.end_first(outcome)

    async def report_unreachable() -> None:
        await _send_to_viewer(websocket, {id_key: entity_id, "status": "unreachable"})

    try:
        early_exit_status = await wait_for_running()
        if early_exit_status is not None:
            ended("session_ended")
            await _send_status(websocket, id_key, entity_id, early_exit_status)
            return

        workflow_run_id = get_workflow_run_id() if get_workflow_run_id else None
        browser_state = await wait_for_browser_state(
            entity_id,
            entity_type,
            workflow_run_id=workflow_run_id,
            organization_id=organization_id,
            on_unreachable=report_unreachable,
        )
        if browser_state is None:
            LOG.warning("Timed out waiting for browser state", **{id_key: entity_id})
            stream_status = "timeout"
            if entity_type == "browser_session":
                try:
                    current_status = await get_current_status()
                except Exception:
                    LOG.warning("Could not refresh browser session status", **{id_key: entity_id}, exc_info=True)
                else:
                    if current_status is not None and (
                        current_status == "session_expired" or is_final_status(current_status)
                    ):
                        stream_status = current_status
            ended("no_frame_timeout" if stream_status == "timeout" else "session_ended")
            await _send_status(websocket, id_key, entity_id, stream_status)
            return

        await start_screencast_loop(
            websocket=websocket,
            browser_state=browser_state,
            entity_id=entity_id,
            entity_type=entity_type,
            check_finalized=check_finalized,
            workflow_run_id=workflow_run_id,
            organization_id=organization_id,
            on_frame_sent=live_stream.frame_sent if live_stream is not None else None,
        )

        final_status = await get_current_status()
        if final_status is None or final_status == "session_expired" or is_final_status(final_status):
            ended("session_ended")
        if final_status is not None:
            try:
                await _send_status(websocket, id_key, entity_id, final_status)
            except Exception:
                ended("viewer_left")
                LOG.debug("Could not send final status (WebSocket likely closed)", **{id_key: entity_id})
        # A status that is not final is the viewer's cue to reconnect.
        ended("stream_error")

    except (WebSocketDisconnect, ConnectionClosedOK):
        ended("viewer_left")
        LOG.info("WebSocket closed during local screencast", **{id_key: entity_id})
    except ConnectionClosedError:
        ended("viewer_left")
        LOG.warning("WebSocket connection error during local screencast", **{id_key: entity_id})
    except Exception:
        ended("stream_error")
        LOG.warning("Error in local screencast", **{id_key: entity_id}, exc_info=True)
    finally:
        await release_browser_state(browser_state, entity_type, entity_id)


async def _local_screencast_for_workflow_run(
    websocket: WebSocket,
    workflow_run_id: str,
    organization_id: str,
) -> None:
    async def wait_for_running() -> str | None:
        deadline = time.monotonic() + WAIT_FOR_RUNNING_TIMEOUT
        while True:
            workflow_run = await app.DATABASE.workflow_runs.get_workflow_run(
                workflow_run_id=workflow_run_id,
                organization_id=organization_id,
            )
            if not workflow_run or workflow_run.organization_id != organization_id:
                return "not_found"
            if workflow_run.status.is_final():
                return workflow_run.status
            if workflow_run.status in (WorkflowRunStatus.running, WorkflowRunStatus.paused):
                return None
            if time.monotonic() >= deadline:
                LOG.warning(
                    "Timed out waiting for running status",
                    workflow_run_id=workflow_run_id,
                    organization_id=organization_id,
                )
                return "timeout"
            await asyncio.sleep(1)

    async def check_finalized() -> bool:
        wr = await app.DATABASE.workflow_runs.get_workflow_run(
            workflow_run_id=workflow_run_id,
            organization_id=organization_id,
        )
        return wr is None or wr.status.is_final()

    async def get_current_status() -> str | None:
        wr = await app.DATABASE.workflow_runs.get_workflow_run(
            workflow_run_id=workflow_run_id,
            organization_id=organization_id,
        )
        return wr.status if wr else None

    await _run_local_screencast(
        websocket=websocket,
        entity_id=workflow_run_id,
        entity_type="workflow_run",
        wait_for_running=wait_for_running,
        check_finalized=check_finalized,
        get_current_status=get_current_status,
        organization_id=organization_id,
    )


async def _local_screencast_for_task(
    websocket: WebSocket,
    task_id: str,
    organization_id: str,
) -> None:
    task_workflow_run_id: str | None = None

    async def wait_for_running() -> str | None:
        nonlocal task_workflow_run_id
        deadline = time.monotonic() + WAIT_FOR_RUNNING_TIMEOUT
        while True:
            task = await app.DATABASE.tasks.get_task(task_id=task_id, organization_id=organization_id)
            if not task:
                return "not_found"
            if task.status.is_final():
                return task.status
            if task.status == TaskStatus.running:
                task_workflow_run_id = task.workflow_run_id
                return None
            if time.monotonic() >= deadline:
                LOG.warning(
                    "Timed out waiting for running status",
                    task_id=task_id,
                    organization_id=organization_id,
                )
                return "timeout"
            await asyncio.sleep(1)

    async def check_finalized() -> bool:
        task = await app.DATABASE.tasks.get_task(task_id=task_id, organization_id=organization_id)
        return task is None or task.status.is_final()

    async def get_current_status() -> str | None:
        task = await app.DATABASE.tasks.get_task(task_id=task_id, organization_id=organization_id)
        return task.status if task else None

    await _run_local_screencast(
        websocket=websocket,
        entity_id=task_id,
        entity_type="task",
        wait_for_running=wait_for_running,
        check_finalized=check_finalized,
        get_current_status=get_current_status,
        organization_id=organization_id,
        get_workflow_run_id=lambda: task_workflow_run_id,
    )


def _browser_session_stream_status(status: str | None) -> str | None:
    # A finer expiry-versus-failure split must come from persisted session state, not this stream alias.
    return "session_expired" if status == PersistentBrowserSessionStatus.timeout else status


async def _local_screencast_for_browser_session(
    websocket: WebSocket,
    browser_session_id: str,
    organization_id: str,
) -> None:
    # The viewer redials any close that carries no final status (streamLifecycle.shouldReconnectStream).
    live_stream = RunStreamConnection(
        organization_id=organization_id,
        viewer_reconnects=True,
        transport="cdp_screencast",
        browser_session_id=browser_session_id,
    )

    async def wait_for_running() -> str | None:
        session = await app.PERSISTENT_SESSIONS_MANAGER.get_session(
            session_id=browser_session_id,
            organization_id=organization_id,
        )
        live_stream.observe_session(session)
        if not session:
            LOG.warning(
                "Browser session not found for organization",
                browser_session_id=browser_session_id,
                organization_id=organization_id,
            )
            return "not_found"
        if is_final_status(session.status):
            return _browser_session_stream_status(session.status)
        return None

    async def check_finalized() -> bool:
        s = await app.PERSISTENT_SESSIONS_MANAGER.get_session(
            session_id=browser_session_id,
            organization_id=organization_id,
        )
        live_stream.observe_session(s)
        return s is None or is_final_status(s.status)

    async def get_current_status() -> str | None:
        s = await app.PERSISTENT_SESSIONS_MANAGER.get_session(
            session_id=browser_session_id,
            organization_id=organization_id,
        )
        live_stream.observe_session(s)
        return _browser_session_stream_status(s.status) if s else None

    try:
        await _run_local_screencast(
            websocket=websocket,
            entity_id=browser_session_id,
            entity_type="browser_session",
            wait_for_running=wait_for_running,
            check_finalized=check_finalized,
            get_current_status=get_current_status,
            organization_id=organization_id,
            live_stream=live_stream,
        )
    finally:
        await live_stream.finish()

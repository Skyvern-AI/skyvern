"""
Provides WS endpoints for streaming messages to/from our frontend application.
"""

import asyncio

import structlog
from fastapi import WebSocket

from skyvern.config import settings
from skyvern.forge import app
from skyvern.forge.sdk.routes.routers import base_router, legacy_base_router
from skyvern.forge.sdk.routes.streaming.auth import auth
from skyvern.forge.sdk.routes.streaming.cdp_input import (
    _reauthorize_stream_periodically,
    _stream_reauthorization_applies,
)
from skyvern.forge.sdk.routes.streaming.channels.message import (
    Loops,
    MessageChannel,
    get_message_channel_for_browser_session,
    get_message_channel_for_workflow_run,
)
from skyvern.forge.sdk.routes.streaming.screenshot import _run_screencast_with_reauthorization
from skyvern.forge.sdk.services.request_principal import get_request_principal
from skyvern.forge.sdk.utils.aio import collect

LOG = structlog.get_logger()


@base_router.websocket("/stream/messages/browser_session/{browser_session_id}")
async def browser_session_messages(
    websocket: WebSocket,
    browser_session_id: str,
    client_id: str | None = None,
) -> None:
    return await messages(
        websocket=websocket,
        browser_session_id=browser_session_id,
        client_id=client_id,
    )


@legacy_base_router.websocket("/stream/messages/workflow_run/{workflow_run_id}")
async def workflow_run_messages(
    websocket: WebSocket,
    workflow_run_id: str,
    client_id: str | None = None,
) -> None:
    return await messages(
        websocket=websocket,
        workflow_run_id=workflow_run_id,
        client_id=client_id,
    )


async def messages(
    websocket: WebSocket,
    browser_session_id: str | None = None,
    workflow_run_id: str | None = None,
    client_id: str | None = None,
) -> None:
    organization_id = await auth(
        websocket=websocket,
        # The message loop navigates, pastes and clears cookies, so it needs execute, not read.
        folder_action="workflow_run.execute",
        folder_resource={"browser_session_id": browser_session_id, "workflow_run_id": workflow_run_id},
    )

    if not organization_id:
        LOG.warning(
            "Authentication failed.",
            browser_session_id=browser_session_id,
            workflow_run_id=workflow_run_id,
        )
        return

    if not client_id:
        LOG.error(
            "No client ID provided.",
            browser_session_id=browser_session_id,
            workflow_run_id=workflow_run_id,
        )
        await websocket.close(code=1002)
        return

    message_channel: MessageChannel
    loops: Loops = []

    if browser_session_id:
        result = await get_message_channel_for_browser_session(
            client_id=client_id,
            browser_session_id=browser_session_id,
            organization_id=organization_id,
            websocket=websocket,
        )
    elif workflow_run_id:
        result = await get_message_channel_for_workflow_run(
            client_id=client_id,
            workflow_run_id=workflow_run_id,
            organization_id=organization_id,
            websocket=websocket,
        )
    else:
        LOG.error(
            "[WS] messages: no browser_session_id or workflow_run_id provided",
            client_id=client_id,
            organization_id=organization_id,
        )
        await websocket.close(code=1002)
        return

    if not result:
        LOG.debug(
            "No message channel found.",
            browser_session_id=browser_session_id,
            workflow_run_id=workflow_run_id,
            organization_id=organization_id,
        )
        await websocket.close(code=1013)
        return

    message_channel, loops = result
    principal = get_request_principal()
    scoped = principal is not None and principal.api_key_access_mode == "scoped"
    reauthorization_task: asyncio.Task[None] | None = None

    try:
        if await _stream_reauthorization_applies(principal, organization_id):
            last_session = message_channel.browser_session

            async def reauthorize() -> bool:
                nonlocal last_session
                if workflow_run_id and not await app.AGENT_FUNCTION.reauthorize_workflow_run_stream(
                    principal,
                    organization_id,
                    workflow_run_id,
                    "browser_session.connect",
                    folder_action="workflow_run.execute",
                    check_membership=True,
                ):
                    return False
                # A verify loop can clear the channel's session; members stay checked against the last one it held.
                if scoped or message_channel.browser_session is not None:
                    last_session = message_channel.browser_session
                if last_session is None:
                    return False
                return await app.AGENT_FUNCTION.reauthorize_browser_session_stream(
                    principal,
                    organization_id,
                    last_session.persistent_browser_session_id,
                    action="browser_session.connect",
                    folder_action="workflow_run.execute",
                    check_membership=True,
                )

            reauthorization_task = asyncio.create_task(
                _reauthorize_stream_periodically(
                    websocket,
                    reauthorize,
                    {"browser_session_id": browser_session_id or "", "workflow_run_id": workflow_run_id or ""},
                    interval=settings.MESSAGE_SCREENSHOT_STREAM_RECHECK_SECONDS,
                )
            )
        LOG.debug(
            "Starting message channel loops.",
            browser_session_id=browser_session_id,
            workflow_run_id=workflow_run_id,
            organization_id=organization_id,
        )
        if reauthorization_task is None:
            await collect(loops)
        elif scoped:
            done, _ = await asyncio.wait([*loops, reauthorization_task], return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        else:
            await _run_screencast_with_reauthorization(collect(loops), reauthorization_task)
    except Exception:
        LOG.exception(
            "An exception occurred in the message loop function(s).",
            browser_session_id=browser_session_id,
            workflow_run_id=workflow_run_id,
            organization_id=organization_id,
        )
    finally:
        if scoped or reauthorization_task is not None:
            if reauthorization_task is not None:
                reauthorization_task.cancel()
            for loop in loops:
                loop.cancel()
            await asyncio.gather(
                *loops, *([reauthorization_task] if reauthorization_task else []), return_exceptions=True
            )
        LOG.debug(
            "Closing the message channel.",
            browser_session_id=browser_session_id,
            workflow_run_id=workflow_run_id,
            organization_id=organization_id,
        )
        await message_channel.close(reason="message-stream-closed")

from __future__ import annotations

import re

import httpx

from skyvern._cli_bootstrap import is_cli_command

_EXPIRED_API_KEY_DETAIL = re.compile(r"This API key expired( on \w{3} \d{1,2}, \d{4})?\.")
_REVOKED_API_KEY_DETAIL = "This API key was revoked"
# The API's details for a key it cannot read or match, as opposed to a key that lacks one permission.
_INVALID_API_KEY_DETAILS = ("Invalid credentials", "Could not validate credentials")


class APIKeyRejectedError(Exception):
    pass


def rejected_api_key_message(
    status_code: int, detail: object, *, mcp_client: bool, expired_or_revoked_only: bool = False
) -> str | None:
    if status_code not in (401, 403) or not isinstance(detail, str):
        return None
    next_step = (
        "Run `skyvern login`, then `skyvern setup` to give this MCP client the new key."
        if mcp_client
        else "Run `skyvern login` to sign in again."
    )
    if expired := _EXPIRED_API_KEY_DETAIL.match(detail):
        return f"Your Skyvern API key expired{expired.group(1) or ''}. {next_step}"
    if detail.startswith(_REVOKED_API_KEY_DETAIL) or (
        not expired_or_revoked_only and detail.startswith(_INVALID_API_KEY_DETAILS)
    ):
        return f"Your Skyvern API key was revoked or is no longer valid. {next_step}"
    return None


def _raise_for_rejected_api_key(response: httpx.Response, *, mcp_client: bool) -> None:
    try:
        detail = response.json().get("detail")
    except (ValueError, AttributeError):
        return
    message = rejected_api_key_message(response.status_code, detail, mcp_client=mcp_client)
    if message is not None:
        raise APIKeyRejectedError(message)


async def raise_for_rejected_api_key_async(response: httpx.Response) -> None:
    if response.status_code in (401, 403):
        await response.aread()
        _raise_for_rejected_api_key(response, mcp_client=not is_cli_command())


def raise_for_rejected_api_key(response: httpx.Response) -> None:
    # Only the CLI's own commands use the synchronous client; MCP tools share the async one.
    if response.status_code in (401, 403):
        response.read()
        _raise_for_rejected_api_key(response, mcp_client=False)

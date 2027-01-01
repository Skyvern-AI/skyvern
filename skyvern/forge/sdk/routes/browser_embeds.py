import base64
import hashlib
from html import escape
from typing import Annotated
from urllib.parse import urlsplit

from fastapi import Depends, HTTPException, Path, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import ValidationError

from skyvern.config import settings
from skyvern.forge import app
from skyvern.forge.agent_functions import record_request_audit_event
from skyvern.forge.sdk.routes.routers import base_router
from skyvern.forge.sdk.schemas.organizations import Organization
from skyvern.forge.sdk.services import browser_embeds, org_auth_service
from skyvern.forge.sdk.services.request_principal import get_request_principal, human_user_id
from skyvern.forge.sdk.services.route_authorization import require_request_actions
from skyvern.forge.sdk.services.stream_embed_token import BrowserEmbedTokenType, mint_browser_embed_token
from skyvern.schemas.browser_embeds import (
    BrowserEmbed,
    BrowserEmbedAccess,
    CreateBrowserEmbedRequest,
    RenewBrowserEmbedRequest,
    StartBrowserEmbedRequest,
    UpdateBrowserEmbedRequest,
)

_SCRIPT = """const frame = document.querySelector("iframe");
const origin = new URL(frame.src).origin;
window.addEventListener("message", event => {
  if (event.source !== frame.contentWindow || event.origin !== origin) return;
  if (event.data?.type === "skyvern:embed:ready") {
    frame.contentWindow.postMessage({
      type: "skyvern:embed:ticket", ticket: frame.dataset.ticket, browserEmbedId: frame.dataset.embed
    }, origin);
  } else if (event.data?.type === "skyvern:embed:restart") {
    location.reload();
  }
});"""
_STYLE = """html,body,iframe{margin:0;border:0;width:100%;height:100%;display:block;background:hsl(0 0% 98%)}
main{display:grid;place-items:center;box-sizing:border-box;min-height:100%;padding:24px;text-align:center;
color:hsl(0 0% 42%);font:14px/20px system-ui, sans-serif}
@media(prefers-color-scheme:dark){html,body,iframe{background:hsl(228 45% 9%)}main{color:hsl(215 20.2% 65.1%)}}"""


def _hash(content: str) -> str:
    return base64.b64encode(hashlib.sha256(content.encode()).digest()).decode()


_SCRIPT_HASH = _hash(_SCRIPT)
_STYLE_HASH = _hash(_STYLE)


def _message_page(message: str, status: int, ancestors: str) -> HTMLResponse:
    sentence = escape(message)
    return HTMLResponse(
        '<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">'
        f"<title>{sentence}</title><style>{_STYLE}</style></head><body><main>{sentence}</main></body></html>",
        status_code=status,
        headers={
            **browser_embeds.NO_STORE,
            "Referrer-Policy": "no-referrer",
            "Content-Security-Policy": (
                f"default-src 'none'; style-src 'sha256-{_STYLE_HASH}'; base-uri 'none'; form-action 'none'; "
                f"frame-ancestors {ancestors}"
            ),
        },
    )


async def _admin(
    organization: Annotated[Organization, Depends(org_auth_service.get_current_org)],
    _authorization: Annotated[None, Depends(require_request_actions(frozenset({"api_key.create"})))],
) -> str:
    await app.AGENT_FUNCTION.require_browser_embed_admin(get_request_principal(), organization.organization_id)
    return organization.organization_id


@base_router.post("/browser_embeds", include_in_schema=False)
async def create_browser_embed(
    request: CreateBrowserEmbedRequest, org: Annotated[str, Depends(_admin)]
) -> BrowserEmbed:
    embed = await app.DATABASE.browser_embeds.create(org, human_user_id(get_request_principal(), org), request)
    await record_request_audit_event(org, "browser_embed.create", "browser_embed", embed.browser_embed_id)
    return embed


@base_router.get("/browser_embeds", include_in_schema=False)
async def list_browser_embeds(org: Annotated[str, Depends(_admin)]) -> list[BrowserEmbed]:
    return await app.DATABASE.browser_embeds.list_active(org)


@base_router.patch("/browser_embeds/{browser_embed_id}", include_in_schema=False)
async def update_browser_embed(
    browser_embed_id: str, settings: UpdateBrowserEmbedRequest, org: Annotated[str, Depends(_admin)]
) -> BrowserEmbed:
    embed = await app.DATABASE.browser_embeds.change_settings(org, browser_embed_id, settings)
    if embed is None:
        raise HTTPException(404, "Browser embed not found")
    await record_request_audit_event(
        org,
        "browser_embed.update",
        "browser_embed",
        browser_embed_id,
        changed_fields=tuple(sorted(settings.model_fields_set)),
    )
    return embed


@base_router.post("/browser_embeds/{browser_embed_id}/turn_off", include_in_schema=False)
async def turn_off_browser_embed(browser_embed_id: str, org: Annotated[str, Depends(_admin)]) -> BrowserEmbed:
    return await browser_embeds.turn_off(org, browser_embed_id, human_user_id(get_request_principal(), org))


@base_router.get("/browser_embeds/{browser_embed_id}/view", include_in_schema=False)
async def view_browser_embed(
    request: Request, browser_embed_id: Annotated[str, Path(pattern="^be_", max_length=40)]
) -> Response:
    if request.headers.get("sec-fetch-dest") != "iframe":
        return _message_page("Open this browser inside its website.", 403, "'none'")
    if not await app.AGENT_FUNCTION.allow_browser_embed_request(browser_embed_id, request):
        return _message_page(browser_embeds.TOO_MANY_REQUESTS, 429, "*")
    headers = {**browser_embeds.NO_STORE, "Referrer-Policy": "no-referrer"}
    embed = await app.DATABASE.browser_embeds.get(browser_embed_id)
    if embed is None:
        raise HTTPException(404, "Browser embed not found", headers=headers)
    parts = urlsplit(settings.SKYVERN_APP_URL)
    host = parts.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    port = f":{parts.port}" if parts.port is not None else ""
    app_origin = f"{parts.scheme}://{host}{port}"
    ancestors = f"{embed.parent_origin} {app_origin}"
    if embed.turned_off_at is not None:
        return _message_page("This browser was turned off.", 410, ancestors)
    headers["Content-Security-Policy"] = (
        f"default-src 'none'; frame-src {app_origin}; script-src 'sha256-{_SCRIPT_HASH}'; "
        f"style-src 'sha256-{_STYLE_HASH}'; base-uri 'none'; form-action 'none'; "
        f"frame-ancestors {ancestors}"
    )
    ticket, _ = mint_browser_embed_token(BrowserEmbedTokenType.ticket, embed.organization_id, browser_embed_id)
    return HTMLResponse(
        f'<!doctype html><html><head><meta charset="utf-8"><style>{_STYLE}</style></head><body>'
        f'<iframe src="{escape(app_origin, quote=True)}/embed/browser" allow="clipboard-read; clipboard-write" '
        f'data-ticket="{escape(ticket, quote=True)}" data-embed="{escape(browser_embed_id, quote=True)}"></iframe>'
        f"<script>{_SCRIPT}</script></body></html>",
        headers=headers,
    )


@base_router.post("/browser_embeds/start", include_in_schema=False)
async def start_browser_embed(request: Request, response: Response) -> BrowserEmbedAccess:
    response.headers.update(browser_embeds.NO_STORE)
    try:
        body = StartBrowserEmbedRequest.model_validate_json(await request.body())
    except ValidationError as exc:
        raise browser_embeds.invalid_token() from exc
    return await browser_embeds.start(body, request)


@base_router.post("/browser_embeds/renew", include_in_schema=False)
async def renew_browser_embed(request: Request, response: Response) -> BrowserEmbedAccess:
    response.headers.update(browser_embeds.NO_STORE)
    try:
        body = RenewBrowserEmbedRequest.model_validate_json(await request.body())
    except ValidationError as exc:
        raise browser_embeds.invalid_token() from exc
    return await browser_embeds.renew(body.token)

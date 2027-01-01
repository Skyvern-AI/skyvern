from datetime import datetime, timedelta

from sqlalchemy import Select, and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from skyvern.forge.sdk.db._error_handling import db_operation, register_passthrough_exception
from skyvern.forge.sdk.db.base_repository import BaseRepository
from skyvern.forge.sdk.db.datetime_utils import naive_utc_now
from skyvern.forge.sdk.db.models import BrowserEmbedModel as Embed
from skyvern.forge.sdk.db.models import PersistentBrowserSessionModel as Browser
from skyvern.forge.sdk.db.repositories.browser_sessions import _take_advisory_xact_lock
from skyvern.forge.sdk.schemas.persistent_browser_sessions import is_final_status
from skyvern.forge.sdk.services.stream_embed_token import DEFAULT_EMBED_TOKEN_TTL, BrowserEmbedClaims, EmbedPolicy
from skyvern.schemas.browser_embeds import (
    BrowserEmbed,
    CreateBrowserEmbedRequest,
    StoredBrowserEmbed,
    UpdateBrowserEmbedRequest,
)
from skyvern.schemas.browser_session_close import BrowserSessionCloseReason
from skyvern.schemas.browser_session_timeouts import MAX_EXTENDED_TIMEOUT


class EmbedTurnedOff(Exception):
    pass


class EmbedLimitReached(Exception):
    pass


START_WINDOW = timedelta(minutes=10)
# No browser stays open longer, so each search can use the index on created_at.
OLDEST_OPEN = timedelta(minutes=MAX_EXTENDED_TIMEOUT + 60)
SEEN_STAMP_AGE = timedelta(seconds=30)

register_passthrough_exception(EmbedTurnedOff)
register_passthrough_exception(EmbedLimitReached)


def _open(browser: Browser) -> bool:
    return browser.completed_at is None and browser.deleted_at is None and not is_final_status(browser.status)


def _ends_at(browser: Browser) -> datetime:
    return browser.created_at + timedelta(minutes=browser.timeout_minutes)


def _due(browser: Browser, now: datetime) -> bool:
    seen_at = browser.last_activity_at or browser.created_at
    return _ends_at(browser) <= now or seen_at < now - DEFAULT_EMBED_TOKEN_TTL


def _in_use(browser: Browser, now: datetime) -> bool:
    closing = browser.close_requested_at is not None or browser.close_reason is not None
    return _open(browser) and not closing and not _due(browser, now)


def _why_close(browser: Browser, embed: Embed, now: datetime) -> BrowserSessionCloseReason | None:
    if _ends_at(browser) <= now:
        return BrowserSessionCloseReason.expired
    if embed.turned_off_at is not None:
        return BrowserSessionCloseReason.user_requested
    # A close that failed leaves its reason without a close request.
    if _due(browser, now) or browser.close_reason is not None:
        return BrowserSessionCloseReason.orphaned
    return None


def _embedded_browsers() -> Select[tuple[Browser, Embed]]:
    return select(Browser, Embed).join(
        Embed,
        and_(Embed.browser_embed_id == Browser.browser_embed_id, Embed.organization_id == Browser.organization_id),
    )


def _viewed(claims: BrowserEmbedClaims) -> Select[tuple[Browser, Embed]]:
    return _embedded_browsers().where(
        Browser.persistent_browser_session_id == claims.browser_session_id,
        Embed.browser_embed_id == claims.browser_embed_id,
        Embed.organization_id == claims.organization_id,
        Embed.turned_off_at.is_(None),
    )


class BrowserEmbedsRepository(BaseRepository):
    @db_operation("create_browser_embed")
    async def create(self, org: str, actor: str | None, request: CreateBrowserEmbedRequest) -> BrowserEmbed:
        async with self.Session() as session:
            row = Embed(organization_id=org, created_by=actor, **request.model_dump())
            session.add(row)
            await session.flush()
            result = BrowserEmbed.model_validate(row)
            await session.commit()
            return result

    @db_operation("list_browser_embeds")
    async def list_active(self, org: str) -> list[BrowserEmbed]:
        async with self.Session() as session:
            rows = await session.scalars(
                select(Embed)
                .where(Embed.organization_id == org, Embed.turned_off_at.is_(None))
                .order_by(Embed.created_at.desc())
            )
            return [BrowserEmbed.model_validate(row) for row in rows]

    @db_operation("get_browser_embed")
    async def get(self, embed_id: str) -> StoredBrowserEmbed | None:
        async with self.Session() as session:
            row = await session.get(Embed, embed_id)
            return StoredBrowserEmbed.model_validate(row) if row else None

    @db_operation("change_browser_embed_settings")
    async def change_settings(
        self, org: str, embed_id: str, settings: UpdateBrowserEmbedRequest
    ) -> BrowserEmbed | None:
        async with self.Session() as session:
            # A setting that is not sent keeps its value, so two admins don't undo each other's change.
            row = await session.scalar(
                update(Embed)
                .where(Embed.browser_embed_id == embed_id, Embed.organization_id == org, Embed.turned_off_at.is_(None))
                .values(**settings.model_dump(exclude_unset=True))
                .returning(Embed)
            )
            if row is None:
                return None
            result = BrowserEmbed.model_validate(row)
            await session.commit()
            return result

    @db_operation("turn_off_browser_embed")
    async def turn_off(self, org: str, embed_id: str, actor: str | None) -> tuple[BrowserEmbed | None, bool]:
        async with self.Session() as session:
            await _take_advisory_xact_lock(session, f"browser_embed:{embed_id}")
            row = await session.scalar(
                select(Embed).where(Embed.browser_embed_id == embed_id, Embed.organization_id == org)
            )
            if row is None:
                return None, False
            if row.turned_off_at is not None:
                return BrowserEmbed.model_validate(row), False
            row.turned_off_at = naive_utc_now()
            row.turned_off_by = actor
            result = BrowserEmbed.model_validate(row)
            await session.commit()
            return result, True

    async def _check_room(self, session: AsyncSession, embed: StoredBrowserEmbed, replacing: str | None) -> None:
        embed_id = embed.browser_embed_id
        await _take_advisory_xact_lock(session, f"browser_embed:{embed_id}")
        places = await session.scalar(
            select(Embed.max_open_browsers).where(
                Embed.browser_embed_id == embed_id,
                Embed.organization_id == embed.organization_id,
                Embed.turned_off_at.is_(None),
            )
        )
        if places is None:
            raise EmbedTurnedOff
        now = naive_utc_now()
        since = now - START_WINDOW
        rows = await session.scalars(
            select(Browser).where(
                Browser.organization_id == embed.organization_id,
                Browser.created_at > now - OLDEST_OPEN,
                Browser.browser_embed_id == embed_id,
                or_(Browser.completed_at.is_(None), Browser.created_at > since),
            )
        )
        browsers = rows.all()
        in_use = sum(_in_use(row, now) and row.persistent_browser_session_id != replacing for row in browsers)
        running = sum(_open(row) for row in browsers)
        started = sum(row.created_at > since for row in browsers)
        # A replaced browser runs until it is closed, so there is room for one beside each browser in use.
        # The limit on starts stops a program that replaces its browser again and again.
        if in_use >= places or running >= 2 * places or started >= 10 + 5 * places:
            raise EmbedLimitReached(f"{in_use} in use, {running} running, {started} started")

    async def stage_session(
        self, session: AsyncSession, embed: StoredBrowserEmbed, session_id: str, replacing: str | None
    ) -> None:
        await self._check_room(session, embed, replacing)
        browser = await session.get_one(Browser, session_id)
        browser.browser_embed_id = embed.browser_embed_id

    @db_operation("check_browser_embed_room")
    async def check_room(self, embed: StoredBrowserEmbed, replacing: str) -> None:
        """Raise what stage_session would raise, and store nothing."""
        async with self.Session() as session:
            await self._check_room(session, embed, replacing)

    @db_operation("browser_embed_stream_policy")
    async def stream_policy(self, claims: BrowserEmbedClaims) -> EmbedPolicy | None:
        async with self.Session() as session:
            row = (await session.execute(_viewed(claims))).one_or_none()
            if row is None:
                return None
            browser, embed = row
            if _due(browser, naive_utc_now()):
                return None
            return EmbedPolicy(list(embed.allowed_browsing_hosts), bool(embed.allow_file_uploads))

    @db_operation("touch_browser_embed_session")
    async def touch(self, claims: BrowserEmbedClaims) -> datetime | None:
        """Mark a browser that can be used as seen, and return its end."""
        async with self.Session() as session:
            browser = await session.scalar(_viewed(claims))
            now = naive_utc_now()
            if browser is None or browser.started_at is None or not _in_use(browser, now):
                return None
            ends_at = _ends_at(browser)
            if browser.last_activity_at is None or browser.last_activity_at < now - SEEN_STAMP_AGE:
                browser.last_activity_at = now
                await session.commit()
            return ends_at

    @db_operation("list_embedded_browsers_to_close")
    async def to_close(
        self, *, embed_id: str | None = None, session_id: str | None = None
    ) -> list[tuple[str, str, BrowserSessionCloseReason]]:
        async with self.Session() as session:
            now = naive_utc_now()
            query = _embedded_browsers().where(
                Browser.created_at > now - OLDEST_OPEN,
                Browser.completed_at.is_(None),
                Browser.close_requested_at.is_(None),
            )
            if embed_id:
                query = query.where(Embed.browser_embed_id == embed_id)
            if session_id:
                query = query.where(Browser.persistent_browser_session_id == session_id)
            return [
                (browser.organization_id, browser.persistent_browser_session_id, reason)
                for browser, embed in await session.execute(query)
                if _open(browser) and (reason := _why_close(browser, embed, now))
            ]

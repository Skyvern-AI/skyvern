"""Where each action of a run happened, for the pictures on the run page.

A filled field is shown on the picture after the action. A clicked thing gets a picture from before the press, because
the press can take it away. That picture is taken while the click tool makes its own checks, and a press never waits for
it: one that is not there yet when the press goes out is dropped, and the action has no place. A thing that holds a
hidden value gets no such picture, because its cover only comes once it has been pressed. The fields filled before the
press move onto its picture, so one picture shows the form as it was sent. An action never fails for any of this, and
the model is not told.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import hashlib
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from functools import partial
from typing import Any, TypeAlias, cast

import structlog
from playwright.async_api import ElementHandle, Frame, Page

from skyvern.forge.taskv3 import input_dispatch
from skyvern.forge.taskv3.input_dispatch import BeforePress, Realm
from skyvern.forge.taskv3.loop import OPENED_LIST_ERROR_CLASSES, ToolHandler, ToolResult
from skyvern.forge.taskv3.target_label import kind_sends_form
from skyvern.utils.contained_effects import contained_effect
from skyvern.webeye.action_deadline import cancellable_driver_call
from skyvern.webeye.actions.actions import TargetBox
from skyvern.webeye.browser_object_predicates import is_page_like
from skyvern.webeye.browser_state import BrowserState
from skyvern.webeye.target_place import SHOWN, TargetPlaces, field_box

LOG = structlog.get_logger()

_ANSWER_BUDGET_SECONDS = 1.0
# After two presses in a row that went out before their picture was there, the run takes no more of them.
_MAX_LATE_PICTURES = 2

# After a press on one of these the form can be gone, but it can also still be filled in.
_LEAVING_KINDS = frozenset({"link", "image", "heading"})

PLACE_TOOL_NAMES = frozenset({"click", "press_key", "type", "select_option", "select_combobox", "file_upload"})

_FIRST_MATCH_JS = """(el, selector) => {
  try {
    return el.isConnected && (document.querySelector(selector) || el.getRootNode().querySelector(selector)) === el;
  } catch (e) {
    return false;
  }
}"""


@dataclass(eq=False)
class FilledField:
    page: Page
    handle: ElementHandle
    # Enter in the field sent the form.
    sends_form: bool = False
    # On the picture after the action, with what the field held then.
    box: TargetBox | None = None
    held: str | None = field(default=None, repr=False)
    # Set once the action has its row.
    action_id: str = ""

    def still_holds(self, held: str | None) -> bool:
        """Whether the field holds the same entry as after the action. A page can use one field again, for example for
        the next person. An entry that is not known counts as the same."""
        if not self.held or held is None:
            return True
        return bool(held) and ("*" in (self.held, held) or self.held in held or held in self.held)


@dataclass(eq=False)
class Press:
    page: Page
    sends_form: bool
    box: TargetBox | None = None
    # The fields filled before the press, with their places on its picture.
    moved: list[tuple[FilledField, TargetBox]] = field(default_factory=list)
    # The new picture, or else the stored one that it equals.
    picture: bytes | None = field(default=None, repr=False)
    artifact_id: str | None = None


ActionPlace: TypeAlias = FilledField | Press


async def take_picture_of_fields(
    browser_state: BrowserState, fields: Sequence[FilledField], only_page: Page | None = None
) -> bytes:
    """The picture after an action, with the places of the fields that the action filled."""
    page = only_page or (await browser_state.get_working_page(prune_excess_pages=False) if fields else None)
    on_page = [filled for filled in fields if filled.page is page]
    places: TargetPlaces | None = None
    if page is None or not on_page:
        picture = await browser_state.take_post_action_screenshot(scrolling_number=0, page=only_page)
    else:
        places = TargetPlaces(page, [filled.handle for filled in on_page])
        picture = await browser_state.take_post_action_screenshot(
            scrolling_number=0, page=page, before_capture=places.before_capture, after_capture=places.after_capture
        )
    # A field can have a place from an earlier picture, and this one can show another tab.
    for filled in fields:
        filled.box = None
    if places is not None:
        for filled, box, held in zip(on_page, places.boxes(picture), places.held()):
            filled.box, filled.held = box, held
    return picture


class _Look:
    """A picture from before a press, with the places of the pressed thing and of the fields filled before it."""

    def __init__(self, page: Page, target: ElementHandle, fields: Sequence[FilledField]) -> None:
        self.page = page
        self.fields = fields
        self.places = TargetPlaces(page, [target, *(filled.handle for filled in fields)])
        self.picture: bytes | None = None


class ActionPlaces:
    """The places of one run: the tools look at the page through it, and the row writer stores what they saw."""

    def __init__(
        self,
        browser_state: BrowserState,
        store_picture: Callable[[bytes], Awaitable[str | None]],
        move_rows: Callable[[Mapping[str, TargetBox], str], Awaitable[None]],
    ) -> None:
        self._browser_state = browser_state
        self._store_picture = store_picture
        self._move_rows = move_rows
        self._waiting: list[FilledField] = []
        self._last_stored: tuple[bytes, str] | None = None
        self._late_pictures = 0
        self._letting_go: set[asyncio.Task[None]] = set()

    @property
    def looks_before_presses(self) -> bool:
        return self._late_pictures < _MAX_LATE_PICTURES

    def count_picture(self, *, late: bool) -> None:
        self._late_pictures = self._late_pictures + 1 if late else 0

    def waiting_fields(self, page: Page) -> list[FilledField]:
        return [filled for filled in self._waiting if filled.page is page]

    async def take(self, look: _Look) -> None:
        """The picture of ``look``, if its thing is in view. Nothing on the page moves or changes for it, because the
        click tool's checks and the press must meet the page as it is."""
        await look.places.before_capture()
        if look.places.state(0) == SHOWN:
            look.picture = await self._browser_state.take_post_action_screenshot(
                scrolling_number=0, page=look.page, animations="allow", caret="initial"
            )
            await look.places.after_capture()

    def show(self, look: _Look, press: Press) -> None:
        """Give ``press`` the places on the look's picture, or nothing if its own is not certain."""
        if look.picture is None:
            return
        target, *fields = look.places.boxes(look.picture)
        if target is None:
            return
        press.box = target
        # A field that was filled twice is there once: for the later row.
        press.moved = list(
            {
                (box.x, box.y, box.width, box.height): (filled, box)
                for filled, box, held in zip(look.fields, fields, look.places.held()[1:])
                if box is not None and filled.still_holds(held)
            }.values()
        )
        if self._last_stored is not None and self._last_stored[0] == _digest(look.picture):
            press.artifact_id = self._last_stored[1]
        else:
            press.picture = look.picture

    def let_go(self, held: Sequence[ElementHandle], tasks: Sequence[asyncio.Task[Any]] = ()) -> None:
        """End ``tasks`` and release what the run held of the page, without a wait. ``held`` is read after the tasks
        have ended, because they can still add to it."""
        for task in tasks:
            task.cancel()

        async def release() -> None:
            if tasks:
                await asyncio.wait(tasks, timeout=_ANSWER_BUDGET_SECONDS)
            await asyncio.gather(*(_quick(handle.dispose) for handle in held))

        if held or tasks:
            letting_go = asyncio.create_task(release())
            self._letting_go.add(letting_go)
            letting_go.add_done_callback(self._letting_go.discard)

    def picture_stored(self, picture: bytes, artifact_id: str | None) -> None:
        self._last_stored = (_digest(picture), artifact_id) if artifact_id is not None else None

    async def for_row(self, place: ActionPlace | None, picture_after: str | None) -> dict[str, Any]:
        """The place's part of the action's row: nothing, unless both the place and its picture are there."""
        artifact_id = picture_after
        if isinstance(place, Press):
            if place.picture is not None:
                picture, place.picture = place.picture, None
                with contained_effect("task_v3 picture before a press"):
                    place.artifact_id = await self._store_picture(picture)
            artifact_id = place.artifact_id
        if place is None or place.box is None or artifact_id is None:
            return {}
        return {"target_box": place.box, "target_screenshot_artifact_id": artifact_id}

    async def row_written(self, place: ActionPlace | None, action_id: str | None) -> None:
        if place is None:
            return
        done: list[ElementHandle] = []
        if place.sends_form:
            done = [filled.handle for filled in self.waiting_fields(place.page)]
            self._waiting = [filled for filled in self._waiting if filled.page is not place.page]
        if isinstance(place, FilledField):
            if action_id and not place.sends_form:
                place.action_id = action_id
                self._waiting.append(place)
            else:
                done.append(place.handle)
        elif place.artifact_id is not None and place.moved:
            with contained_effect("task_v3 fields on the picture of a press"):
                await self._move_rows({filled.action_id: box for filled, box in place.moved}, place.artifact_id)
        self.let_go(done)


class _ClickLook:
    """The picture for one click, taken beside the click tool's own checks."""

    def __init__(self, places: ActionPlaces, realm: Realm, selector: str, kind: str | None) -> None:
        self.press: Press | None = None
        self._places = places
        self._realm = realm
        self._selector = selector
        self._sends_form = kind_sends_form(kind)
        self._moves_fields = self._sends_form or kind in _LEAVING_KINDS
        self._target: ElementHandle | None = None
        self._held: list[ElementHandle] = []
        self._look: _Look | None = None
        self._taking: asyncio.Task[None] | None = None
        self._late = False
        self._check: asyncio.Task[bool] | None = None
        self._tasks: list[asyncio.Task[Any]] = []

    def begin(self, handle: ElementHandle | None) -> None:
        if self._places.looks_before_presses:
            self._taking = asyncio.create_task(self._take(handle))
            self._tasks.append(self._taking)

    def before_press(self, realm: Realm, by_key: bool, /) -> None:
        self.press = Press(_page_of(realm), self._sends_form)
        if self._look is not None and self._look.picture is not None:
            # Goes out before the press's own calls, so the page answers for the moment right before the press.
            self._check = asyncio.create_task(self._goes_to_target(realm))
            self._tasks.append(self._check)
        elif self._taking is not None and not self._taking.done():
            self._taking.cancel()
            self._late = True

    def end(self) -> None:
        """Give the press its place if everything for it is there by now."""
        if self.press is not None and self._taking is not None:
            self._places.count_picture(late=self._late)
        check = self._check
        if self.press and self._look and check and check.done() and not check.cancelled() and check.result():
            self._places.show(self._look, self.press)
        self._places.let_go(self._held, self._tasks)

    async def _take(self, handle: ElementHandle | None) -> None:
        try:
            if handle is None:
                handle = self._hold(await cancellable_driver_call(partial(self._realm.query_selector, self._selector)))
            self._target = handle
            if handle is not None and not self._moves_fields:
                # The real checkbox is often transparent, on top of a drawn one.
                handle = self._hold(await field_box(handle))
            if handle is not None:
                page = _page_of(self._realm)
                self._look = _Look(page, handle, self._places.waiting_fields(page) if self._moves_fields else [])
                await self._places.take(self._look)
        except Exception:
            LOG.debug("task_v3 could not take a picture before a press", exc_info=True)

    def _hold(self, handle: ElementHandle | None) -> ElementHandle | None:
        if handle is not None:
            self._held.append(handle)
        return handle

    async def _goes_to_target(self, realm: Realm) -> bool:
        """Whether the press goes to the thing on the picture. The page can have replaced it since."""
        if self._target is None or realm is not self._realm:
            return False
        try:
            return await self._target.evaluate(_FIRST_MATCH_JS, self._selector) is True
        except Exception:
            return False


class _Enter:
    """Whether a tool pressed Enter, which sends the form. What `type` clicks to get into its field is no press."""

    def __init__(self) -> None:
        self.press: Press | None = None

    def before_press(self, realm: Realm, by_key: bool, /) -> None:
        if by_key:
            self.press = Press(_page_of(realm), sends_form=True)


def with_place(
    tool_name: str,
    handler: ToolHandler,
    places: ActionPlaces,
    *,
    page_slot: Sequence[Page],
    realm_slot: Sequence[Realm],
    handle_slot: Sequence[ElementHandle],
    kind_slot: Sequence[str | None],
    hidden_slot: Sequence[bool],
) -> ToolHandler:
    """Carry the action's place on the tool's result. The slots are the running call's: its page, the frame, the live
    element of its ref or mark, the kind of its target, and whether the target holds a hidden value."""

    def realm_of_call() -> Realm | None:
        return realm_slot[0] if realm_slot else page_slot[0] if page_slot else None

    async def click(args: dict[str, Any]) -> ToolResult:
        realm, selector = realm_of_call(), args.get("selector")
        if realm is None or not isinstance(selector, str) or not selector:
            return await handler(args)
        look = _ClickLook(places, realm, selector, kind_slot[0] if kind_slot else None)
        if not any(hidden_slot):
            look.begin(handle_slot[0] if handle_slot else None)
        try:
            with _before_presses(look.before_press):
                result = await handler(args)
        finally:
            look.end()
        return dataclasses.replace(result, place=look.press) if look.press and await _reached(result) else result

    async def press_key(args: dict[str, Any]) -> ToolResult:
        enter = _Enter()
        with _before_presses(enter.before_press):
            result = await handler(args)
        return dataclasses.replace(result, place=enter.press) if result.status == "ok" else result

    async def fill(args: dict[str, Any]) -> ToolResult:
        realm, selector = realm_of_call(), args.get("selector")
        found: list[ElementHandle] = []
        finding: list[asyncio.Task[None]] = []
        if realm is not None and isinstance(selector, str) and selector and not handle_slot:
            # Asked before the tool runs, so that a field of the same name on a page that opens meanwhile is never
            # taken for this one.
            finding.append(asyncio.create_task(_find(realm, selector, found)))
        enter = _Enter()
        shown: ElementHandle | None = None
        try:
            with _before_presses(enter.before_press if tool_name == "type" and args.get("press_enter") else None):
                result = await handler(args)
            # The slot is read again: the tool puts the new element there when the page has replaced the field.
            handle = handle_slot[0] if handle_slot else found[0] if found else None
            if result.status == "ok" and selector and handle is not None:
                shown = await _quick(partial(field_box, handle))
        finally:
            places.let_go(found, finding)
        if result.status != "ok" or realm is None:
            return result
        place: ActionPlace | None = enter.press
        if shown is not None:
            place = FilledField(_page_of(realm), shown, sends_form=place is not None)
        return result if place is None else dataclasses.replace(result, place=place)

    return {"click": click, "press_key": press_key}.get(tool_name, fill)


@contextlib.contextmanager
def _before_presses(note: BeforePress | None) -> Iterator[None]:
    token = input_dispatch.before_press_var.set(note)
    try:
        yield
    finally:
        input_dispatch.before_press_var.reset(token)


async def _reached(result: ToolResult) -> bool:
    """Whether the click's target got the press. Otherwise neither its place nor the sent form is certain."""
    if result.status != "ok" and result.error_class not in OPENED_LIST_ERROR_CLASSES:
        return False
    return (await input_dispatch.read_press_landed()).landed not in ("same_document_other", "outer_document")


async def _find(realm: Realm, selector: str, found: list[ElementHandle]) -> None:
    handle = await _quick(partial(realm.query_selector, selector))
    if handle is not None:
        found.append(handle)


async def _quick(call: Callable[[], Awaitable[Any]]) -> Any:
    try:
        async with asyncio.timeout(_ANSWER_BUDGET_SECONDS):
            return await cancellable_driver_call(call)
    except Exception:
        LOG.debug("task_v3 got no answer about an action's place", exc_info=True)
        return None


def _page_of(realm: Realm) -> Page:
    return cast(Page, realm if is_page_like(realm) else cast(Frame, realm).page)


def _digest(picture: bytes) -> bytes:
    return hashlib.sha256(picture).digest()

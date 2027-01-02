"""Where a pressed thing or a filled field is on a picture of its page.

A place is only given when it is certain: the thing is whole and uncovered in the window, and it is in the same place
right before and right after the picture. A wrong place is worse than none, so everything else gives none.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from functools import partial
from io import BytesIO
from typing import Any

import structlog
from PIL import Image
from playwright.async_api import ElementHandle, Page

from skyvern.webeye.action_deadline import cancellable_driver_call
from skyvern.webeye.actions.actions import TargetBox

LOG = structlog.get_logger()

_READ_TIMEOUT_SECONDS = 1.0
# A button may lift a little under the pointer.
_SAME_PLACE_PX = 3.0
_SAME_CENTER_PX = 2.0
_PICTURE_SIZE_SLACK_PX = 2.0

SHOWN = "shown"
_UNKNOWN = "unknown"

# Null when the picture would show only a zoomed part of the window. A phone page that is zoomed out shows all of it.
_WINDOW_JS = """() => {
  const view = window.visualViewport;
  const whole = !view || (view.width >= innerWidth - 20 && view.height >= innerHeight - 20
    && view.offsetLeft < 1 && view.offsetTop < 1);
  return whole ? [innerWidth, innerHeight] : null;
}"""

# Answers with the points that show the thing, or with the reason why it has no place. `settle` also asks the browser
# which part of it all scrolling areas and frames around it leave visible, and whether it still moves: one frame.
_SHOWN_JS = r"""async (el, settle) => {
  const rect = () => el.getBoundingClientRect();
  let box = rect();
  if (!el.isConnected || box.width < 4 || box.height < 4) return 'hidden';
  const drawn = { visibilityProperty: true, opacityProperty: true, contentVisibilityAuto: true };
  if (el.checkVisibility && !el.checkVisibility(drawn)) return 'hidden';
  if (settle) {
    const entry = await new Promise((resolve) => {
      const observer = new IntersectionObserver((entries) => done(entries[entries.length - 1]));
      const timer = setTimeout(() => done(null), 200);
      const done = (seen) => { clearTimeout(timer); observer.disconnect(); resolve(seen); };
      observer.observe(el);
    });
    if (!entry) return 'unknown';
    const whole = entry.boundingClientRect, visible = entry.intersectionRect;
    if (visible.width < whole.width - 1 || visible.height < whole.height - 1) return 'out_of_view';
    const now = rect();
    if (['x', 'y', 'width', 'height'].some((side) => Math.abs(now[side] - box[side]) > 0.5)) return 'moving';
    box = now;
  }
  // The empty parts of a drawing answer for the whole drawing.
  let body = el;
  while (body.ownerSVGElement) body = body.ownerSVGElement;
  const own = (hit) => {
    if (!hit) return false;
    for (let n = hit; n; n = n.assignedSlot || n.parentNode || n.host) {
      if (n === body || (n.tagName === 'LABEL' && n.control === el)) return true;
    }
    if (el.tagName === 'LABEL' && el.control === hit) return true;
    // An icon that lies on the thing, as in a search field.
    const on = hit.getBoundingClientRect();
    return on.left >= box.left - 1 && on.top >= box.top - 1 && on.right <= box.right + 1 && on.bottom <= box.bottom + 1;
  };
  const center = [box.left + box.width / 2, box.top + box.height / 2];
  const lines = [...el.getClientRects()].filter((line) => line.width >= 1 && line.height >= 1).slice(0, 5);
  const inset = [Math.min(2, box.width / 4), Math.min(2, box.height / 4)];
  const points = lines.length > 1 ? lines.map((line) => [line.left + line.width / 2, line.top + line.height / 2]) : [
    center, [box.left + inset[0], center[1]], [box.right - inset[0], center[1]],
    [center[0], box.top + inset[1]], [center[0], box.bottom - inset[1]],
  ];
  const root = el.getRootNode();
  if (!points.every(([x, y]) => own(root.elementFromPoint(x, y)))) return 'covered';
  return { points: [center, ...points], framed: window.parent !== window };
}"""

# The same points in the document around a frame, or null where something there covers the frame.
_FRAME_POINTS_JS = """(owner, points) => {
  const box = owner.getBoundingClientRect();
  const style = getComputedStyle(owner);
  const left = box.left + owner.clientLeft + parseFloat(style.paddingLeft);
  const top = box.top + owner.clientTop + parseFloat(style.paddingTop);
  const root = owner.getRootNode();
  const here = points.map(([x, y]) => [left + x, top + y]);
  return here.every(([x, y]) => root.elementFromPoint(x, y) === owner) ? here : null;
}"""

# What a field holds, to tell later whether it still holds the same entry: only letters and digits, because a page can
# write "1200" as "1,200.00". Null for what shows no entry, such as a file picker, and never the text of a password.
_HELD_JS = r"""(el) => {
  const fields = 'input, select, textarea';
  const inputs = el.matches(fields) ? [el] : [...el.querySelectorAll(fields)];
  if (el.control) inputs.push(el.control);
  if (inputs.some((n) => ['file', 'checkbox', 'radio'].includes(n.type))) return null;
  if (!inputs.includes(el) && el.offsetHeight > 240) return null;
  const words = inputs.map((n) => n.type === 'password' ? n.value && '*'
    : n.tagName === 'SELECT' ? [...n.selectedOptions].map((option) => option.text).join(' ') : n.value);
  if (!inputs.includes(el)) words.push(typeof el.value === 'string' ? el.value : el.innerText);
  return words.join(' ').toLowerCase().replace(/[^\p{L}\p{N}*]/gu, '').slice(0, 200);
}"""

_THING_JS = f"async (el, settle) => [await ({_SHOWN_JS})(el, settle), ({_HELD_JS})(el)]"

SEEN_JS = r"""(n, size) => {
  const box = n.getBoundingClientRect();
  return box.width >= size && box.height >= size
    && (!n.checkVisibility || n.checkVisibility({ visibilityProperty: true, opacityProperty: true }));
}"""

# Whether an element shows as a box of its own, such as a button or a card, and not as plain text.
DRAWN_JS = r"""(n) => {
  const style = getComputedStyle(n);
  const ink = (color) => !/^rgba\(.*,\s*0\)$|\/\s*0\)$/.test(color);
  return ink(style.backgroundColor) || style.backgroundImage !== 'none' || style.boxShadow !== 'none'
    || ['Top', 'Right', 'Bottom', 'Left'].some((side) => (
      parseFloat(style[`border${side}Width`]) > 0 && style[`border${side}Style`] !== 'none'
      && ink(style[`border${side}Color`])))
    || (style.outlineStyle !== 'none' && parseFloat(style.outlineWidth) > 0 && ink(style.outlineColor));
}"""

# What a person sees as the field: the field itself, or, for a file picker without a picture of its own and for the
# two pixels wide search field of a custom list, its label or the smallest drawn box around it with no other field in it.
# The boxes that take one code are one field: what holds them all, unless it holds much more.
_FIELD_BOX_JS = (
    r"""(el) => {
  if (!el.isConnected) return null;
  const seen = """
    + SEEN_JS
    + r""";
  const drawn = """
    + DRAWN_JS
    + r""";
  const code = '[data-skyvern-otp-box="1"]';
  const boxes = el.matches(code) ? [...el.getRootNode().querySelectorAll(code)] : [];
  if (boxes.length > 1) {
    let row = el;
    while (row && !boxes.every((box) => row.contains(box))) row = row.parentElement;
    const all = boxes.map((box) => box.getBoundingClientRect());
    const span = (from, to) => Math.max(...all.map((box) => box[to])) - Math.min(...all.map((box) => box[from]));
    const held = row && row.getBoundingClientRect();
    return held && held.width * held.height <= 2 * span('left', 'right') * span('top', 'bottom') ? row : null;
  }
  if (seen(el, 8)) return el;
  const labels = [...(el.labels || [])].filter((n) => seen(n, 8));
  if (['checkbox', 'radio'].includes(el.type) && labels.length) return labels[0];
  const fields = 'input:not([type=hidden]), select, textarea, [contenteditable=""], [contenteditable=true]';
  const other = (field) => field !== el && field.tabIndex >= 0 && field.getClientRects().length > 0;
  const picker = el.type === 'file';
  const own = picker && labels.find(drawn);
  if (own) return own;
  const plain = (picker && labels[0]) || null;
  let node = el;
  for (let hops = 0; hops < 12; hops++) {
    node = node.assignedSlot || node.parentElement || (node.getRootNode().host || null);
    if (!node || node === document.body || node === document.documentElement) return plain;
    if ([...node.querySelectorAll(fields)].some(other)) return plain;
    if (node.getBoundingClientRect().height > 240) return plain;
    if (seen(node, 8) && drawn(node)) return node;
  }
  return plain;
}"""
)


@dataclass(frozen=True)
class _Seen:
    state: str
    box: tuple[float, float, float, float] | None = None
    held: str | None = field(default=None, repr=False)


@dataclass(frozen=True)
class _Reading:
    window: tuple[float, float] | None
    things: tuple[_Seen, ...]


async def field_box(handle: ElementHandle) -> ElementHandle | None:
    """The thing to show for a filled field, as a handle of its own, or None. Raises if the field's page is gone."""
    found = await cancellable_driver_call(partial(handle.evaluate_handle, _FIELD_BOX_JS))
    element = found.as_element()
    if element is None:
        await cancellable_driver_call(found.dispose)
    return element


class TargetPlaces:
    """The places of ``targets`` on one picture of ``page``. ``before_capture`` and ``after_capture`` read them on both
    sides of the picture. They never raise, so they can be handed to the picture function."""

    def __init__(self, page: Page, targets: Sequence[ElementHandle]) -> None:
        self._page = page
        self._targets = tuple(targets)
        self._before: _Reading | None = None
        self._after: _Reading | None = None

    def state(self, index: int) -> str:
        return self._before.things[index].state if self._before is not None else _UNKNOWN

    def held(self) -> list[str | None]:
        """What each target held right before the picture, None where that is not known."""
        return [thing.held for thing in self._before.things] if self._before else [None] * len(self._targets)

    async def before_capture(self) -> None:
        self._after = None
        self._before = await self._read(settle=True)

    async def after_capture(self) -> None:
        self._after = await self._read(settle=False)

    def boxes(self, picture: bytes) -> list[TargetBox | None]:
        before, after = self._before, self._after
        if before is None or after is None or before.window is None or before.window != after.window:
            return [None] * len(self._targets)
        try:
            with Image.open(BytesIO(picture)) as image:
                width, height = image.size
            scale = width / before.window[0]
            if abs(height - before.window[1] * scale) <= _PICTURE_SIZE_SLACK_PX:
                return [_place(was, now, scale, width, height) for was, now in zip(before.things, after.things)]
        except Exception:
            LOG.debug("Could not work out the places on a picture", exc_info=True)
        return [None] * len(self._targets)

    async def _read(self, *, settle: bool) -> _Reading | None:
        try:
            async with asyncio.timeout(_READ_TIMEOUT_SECONDS):
                window, *things = await asyncio.gather(
                    _answer(partial(self._page.evaluate, _WINDOW_JS)),
                    *(self._see(target, settle) for target in self._targets),
                )
            return _Reading((window[0], window[1]) if window else None, tuple(things))
        except Exception:
            LOG.debug("Could not read the places of a picture", exc_info=True)
            return None

    async def _see(self, target: ElementHandle, settle: bool) -> _Seen:
        box, answer = await asyncio.gather(
            _answer(target.bounding_box), _answer(partial(target.evaluate, _THING_JS, settle))
        )
        shown, held = answer if answer else (_UNKNOWN, None)
        if isinstance(shown, str):
            return _Seen(shown, held=held)
        points = await _answer(partial(_in_page, target, shown["points"])) if shown["framed"] else shown["points"]
        if not box or not points:
            return _Seen(_UNKNOWN, held=held)
        # The driver and the page must mean the same place: a frame that is scaled or turned would shift it.
        x, y = points[0]
        off = max(abs(box["x"] + box["width"] / 2 - x), abs(box["y"] + box["height"] / 2 - y))
        if not off <= _SAME_CENTER_PX:
            return _Seen(_UNKNOWN, held=held)
        return _Seen(SHOWN, (box["x"], box["y"], box["width"], box["height"]), held)


async def _answer(call: Callable[[], Awaitable[Any]]) -> Any:
    """What the page answered, or None. One thing that is gone must not cost the others their place."""
    try:
        return await cancellable_driver_call(call)
    except Exception:
        LOG.debug("Could not read a target's place", exc_info=True)
        return None


async def _in_page(target: ElementHandle, points: list[list[float]]) -> list[list[float]] | None:
    frame = await target.owner_frame()
    while frame is not None and frame.parent_frame is not None:
        owner = await frame.frame_element()
        points = await owner.evaluate(_FRAME_POINTS_JS, points)
        await owner.dispose()
        if not points:
            return None
        frame = frame.parent_frame
    return points


def _place(was: _Seen, now: _Seen, scale: float, width: int, height: int) -> TargetBox | None:
    if was.box is None or now.box is None:
        return None
    if any(not abs(before - after) <= _SAME_PLACE_PX for before, after in zip(was.box, now.box)):
        return None
    x, y, box_width, box_height = was.box
    left, top = max(0, math.floor(x * scale)), max(0, math.floor(y * scale))
    right = min(width, math.ceil((x + box_width) * scale))
    bottom = min(height, math.ceil((y + box_height) * scale))
    if right <= left or bottom <= top:
        return None
    return TargetBox(x=left, y=top, width=right - left, height=bottom - top)

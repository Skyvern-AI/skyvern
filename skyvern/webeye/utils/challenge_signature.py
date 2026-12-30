"""Challenge vendor signature and on-screen challenge-frame probe. The signature is also spliced into a JavaScript
regex literal, so it must stay in syntax both engines share: no named groups, no lookbehind, no ``/``."""

from __future__ import annotations

import asyncio
import math
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from urllib.parse import urlsplit

from playwright.async_api import Frame

from skyvern.webeye.utils.recaptcha_variant import recaptcha_anchor

CHALLENGE_VENDOR_SIGNATURE = (
    r"captcha|turnstile|challenges\.cloudflare|arkoselabs|funcaptcha|datadome|perimeterx"
    r"|verify you are human|security challenge"
)
CHALLENGE_VENDOR_FRAME_URL = re.compile(CHALLENGE_VENDOR_SIGNATURE, re.IGNORECASE)
_HCAPTCHA_WIDGET_PATH = re.compile(r"/captcha/v1/[A-Za-z0-9]+/static/hcaptcha(?:-enclave)?\.html")
_RECAPTCHA_WIDGET_PATHS = {
    "/recaptcha/api2/anchor",
    "/recaptcha/api2/bframe",
    "/recaptcha/enterprise/anchor",
    "/recaptcha/enterprise/bframe",
}


class ChallengeVendor(StrEnum):
    """A bot-defense vendor whose challenge page a deployment can hand to its own handler."""

    DATADOME = "datadome"
    PERIMETERX = "perimeterx"
    BOTSHIELD = "botshield"


# A managed widget preloads small (a bordered 1x1 iframe measures 25) and grows when it challenges, so an area at or
# under this is a placeholder. ponytail: one sentinel for every vendor; revisit if a real widget ships under 16x16.
CHALLENGE_FRAME_PLACEHOLDER_AREA = 256.0

# A full-size preload can be off-viewport, clipped, or hidden by style and still report its whole box.
# checkVisibility answers style and IntersectionObserver answers geometry, ancestor clip rects included.
_CHALLENGE_FRAME_ONSCREEN_SIZE_JS = """
el => {
  if (el.checkVisibility && !el.checkVisibility({
    opacityProperty: true, visibilityProperty: true, contentVisibilityAuto: true,
  })) return [0, 0];
  return new Promise(resolve => {
    let observer = null;
    let timer = null;
    const done = size => {
      if (observer) observer.disconnect();
      if (timer) clearTimeout(timer);
      resolve(size);
    };
    observer = new IntersectionObserver(entries => {
      const rect = entries[entries.length - 1].intersectionRect;
      done([rect.width, rect.height]);
    });
    timer = setTimeout(() => done(null), 1000);
    observer.observe(el);
  });
}
"""


_ELEMENT_STYLE_VISIBLE_JS = """
el => !el.checkVisibility || el.checkVisibility({
  opacityProperty: true, visibilityProperty: true, contentVisibilityAuto: true,
})
"""


async def _frame_element_style_visible(frame: Frame) -> bool | None:
    try:
        element = await frame.frame_element()
        return bool(await element.evaluate(_ELEMENT_STYLE_VISIBLE_JS))
    except Exception:
        return None


async def _embedding_frames_style_visible(frame: Frame) -> bool | None:
    """Whether every iframe embedding this one is visible by style, since style is judged per document and a hidden
    ancestor iframe still lets this frame report its full box; None when none reads as hidden but one could not be
    read."""
    ancestors: list[Frame] = []
    current = frame.parent_frame
    while current is not None and current.parent_frame is not None:
        ancestors.append(current)
        current = current.parent_frame
    visible = await asyncio.gather(*(_frame_element_style_visible(ancestor) for ancestor in ancestors))
    if False in visible:
        return False
    return None if None in visible else True


# The script's own timer cannot fire in a renderer that never yields, so the deadline is held here.
_CHALLENGE_FRAME_PROBE_TIMEOUT_SECONDS = 2.0


async def challenge_frame_rendered_size(frame: Frame) -> tuple[float, float] | None:
    """On-screen width and height of the frame's own element, or None when it cannot be measured in time."""
    try:
        return await asyncio.wait_for(
            _measure_challenge_frame_size(frame), timeout=_CHALLENGE_FRAME_PROBE_TIMEOUT_SECONDS
        )
    except Exception:
        return None


async def challenge_frame_rendered_area(frame: Frame) -> float | None:
    size = await challenge_frame_rendered_size(frame)
    return None if size is None else size[0] * size[1]


async def _measure_challenge_frame_size(frame: Frame) -> tuple[float, float] | None:
    element = await frame.frame_element()
    size = await element.evaluate(_CHALLENGE_FRAME_ONSCREEN_SIZE_JS)
    if size is None:
        return None
    embedding_visible = await _embedding_frames_style_visible(frame)
    if embedding_visible is None:
        return None
    width, height = float(size[0]), float(size[1])
    # The observer runs in the page's own JavaScript world, so a page that replaces it can report any number.
    if not (math.isfinite(width) and math.isfinite(height)):
        return None
    return (width, height) if embedding_visible else (0.0, 0.0)


@dataclass(frozen=True)
class LandedPage:
    """The page that is there after a look at a challenge, when nothing confirms that the challenge is passed.
    ``address`` has no query, and each part of its path that is not made of plain words is hidden."""

    address: str
    http_status: int | None
    after_click: bool = False
    # Whether it is still the challenge's own page, only without its script. None when nothing was compared.
    same_page: bool | None = None
    # None when the frames on the page were not read.
    captcha_frame: bool | None = None
    # The page moved on there after the last look, so nothing on it was read.
    unread: bool = False

    def facts(self) -> str:
        did = "clicked a checkbox" if self.after_click else "clicked nothing"
        if self.unread:
            return (
                f"The solver {did}. After its last look the page moved on to {self.address}. The solver could not "
                "check the new page."
            )
        if self.same_page is None:
            now = "the page is now"
        elif self.same_page:
            now = "the challenge's script is gone, but the page did not change: it is still"
        else:
            now = "the challenge is gone: the page is now"
        status = "unknown" if self.http_status is None else self.http_status
        frame = ""
        if self.captcha_frame is not None:
            frame = (
                ", and a captcha frame is on it" if self.captcha_frame else ", and no captcha frame is visible on it"
            )
        return f"The solver {did}, and {now} {self.address}, HTTP status {status}{frame}."


@dataclass(frozen=True)
class ChallengeRefusal:
    """The HTTP error that a request of a Cloudflare challenge was answered with, and the error number in the answer."""

    http_status: int
    error: str


@dataclass(frozen=True)
class TurnstileState:
    """A Cloudflare Turnstile widget as the solver last read it: pending, unless it has passed, was refused, or could
    not be read."""

    id: str | None
    passed: bool = False
    hidden: bool = False
    refusal: ChallengeRefusal | None = None
    unread: bool = False

    def phrase(self) -> str:
        if self.unread:
            return f"{self.id or 'a frame that'} could not be read"
        if self.passed:
            state = "passed"
        elif self.refusal is not None:
            state = f"refused (HTTP status {self.refusal.http_status}, error {self.refusal.error})"
        else:
            state = "pending"
        return f"{self.id} (hidden) {state}" if self.hidden else f"{self.id} {state}"


def turnstile_phrases(turnstiles: Sequence[TurnstileState]) -> str:
    return "; ".join(turnstile.phrase() for turnstile in turnstiles)


def turnstiles_sentence(turnstiles: Sequence[TurnstileState]) -> str:
    if not turnstiles:
        return ""
    return f"Cloudflare Turnstile widgets at the solver's last look: {turnstile_phrases(turnstiles)}."


# A check that its caller stops counts as a failed try, so it ends this long before that.
_SOLVER_CHECK_END_MARGIN_S = 1.0


@dataclass(frozen=True)
class SolverTimeLimit:
    """When the caller of a solver check stops it, in event-loop time. A check that turns out to need longer can move
    that moment, at most to ``latest``."""

    timeout: asyncio.Timeout
    latest: float

    @property
    def end_by(self) -> float:
        return self._stops_at() - _SOLVER_CHECK_END_MARGIN_S

    def extend_to(self, end_by: float) -> None:
        self.timeout.reschedule(max(self._stops_at(), min(end_by + _SOLVER_CHECK_END_MARGIN_S, self.latest)))

    def _stops_at(self) -> float:
        when = self.timeout.when()
        return self.latest if when is None else when


@dataclass(frozen=True)
class SolverExtensionCheck:
    """What a deployment's solver extension found on the page. ``label`` names what it found, or what it looked for
    when it found nothing; ``unfinished`` means one of its looks did not finish and no other found a challenge, and with
    ``found`` that the challenge stayed without anything to act on. ``target_on_screen`` is whether its detectors saw
    the challenge's widget or page on screen or found a point to click on one; None when the deployment does not record
    it. ``passed_by_itself`` is whether a Cloudflare widget passed without a click, and None when none has passed; its
    pass says nothing about another captcha.
    ``landed_on`` is the page that is there now, when nothing confirms that a full-page challenge is passed.
    ``turnstiles`` has the state of each Cloudflare Turnstile widget, also of one that a solve left open."""

    found: bool
    solved: bool
    label: str | None = None
    unfinished: bool = False
    target_on_screen: bool | None = None
    passed_by_itself: bool | None = None
    landed_on: LandedPage | None = None
    turnstiles: tuple[TurnstileState, ...] = ()


@dataclass(frozen=True)
class ChallengeFrameReading:
    """Vendor-named child frames measured on screen above placeholder size, as "'<literal>' WxH px", and how many
    vendor-named frames could not be measured. ``vendor`` is the first rendered frame's literal."""

    vendor: str | None
    rendered: tuple[str, ...]
    unmeasured: int
    reporting_service: str | None = None

    def rendered_sentence(self) -> str:
        if self.rendered:
            more = f" and {len(self.rendered) - 3} more" if len(self.rendered) > 3 else ""
            return "Frames on screen whose address names a captcha vendor: " + ", ".join(self.rendered[:3]) + more + "."
        return "" if self.unmeasured else "Frames on screen whose address names a captcha vendor: none."

    def unmeasured_phrase(self) -> str:
        noun = "frame" if self.unmeasured == 1 else "frames"
        return f"{self.unmeasured} {noun} whose address names a captcha vendor could not be measured"

    def frames_sentence(self) -> str:
        sentences = [self.rendered_sentence()]
        if self.unmeasured:
            sentences.append(self.unmeasured_phrase() + ".")
        return " ".join(sentence for sentence in sentences if sentence)


def is_passive_recaptcha_badge(url: str | None) -> bool:
    """Invisible reCAPTCHA and v3 keep this anchor on screen as a badge on every page; a challenge they raise opens
    in a separate bframe, which still counts."""
    anchor = recaptcha_anchor(url)
    return anchor is not None and anchor[1] == "invisible"


def _widget_reporting_service(url: str, matches_custom_hcaptcha: Callable[[str], bool] | None) -> str | None:
    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ""
    except ValueError:
        return None
    if parsed.scheme != "https":
        return None
    if (host == "hcaptcha.com" or host.endswith(".hcaptcha.com")) and _HCAPTCHA_WIDGET_PATH.fullmatch(parsed.path):
        return "hcaptcha"
    if host in ("www.google.com", "www.recaptcha.net") and parsed.path in _RECAPTCHA_WIDGET_PATHS:
        return "recaptcha"
    if matches_custom_hcaptcha is not None and matches_custom_hcaptcha(url):
        return "hcaptcha"
    return None


async def challenge_frame_reading(
    frames: list[Frame], *, matches_custom_hcaptcha: Callable[[str], bool] | None = None
) -> ChallengeFrameReading:
    # A captured frame can navigate away before this runs, so each is matched on its current URL.
    candidates = []
    for frame in frames:
        url = frame.url or ""
        match = CHALLENGE_VENDOR_FRAME_URL.search(url)
        if match is not None and not is_passive_recaptcha_badge(url):
            candidates.append((frame, match.group(0).casefold(), url))
    sizes = await asyncio.gather(*(challenge_frame_rendered_size(frame) for frame, _, _ in candidates))
    shown = [
        (frame, literal, url, size)
        for (frame, literal, url), size in zip(candidates, sizes, strict=True)
        if size is not None and size[0] * size[1] > CHALLENGE_FRAME_PLACEHOLDER_AREA
    ]
    # URLs can contain tenant identifiers or secrets. Keep only fixed labels and verify the first measured frame
    # still has the URL that identified it.
    reporting_service = None
    if shown:
        frame, literal, url, _ = shown[0]
        if literal == "captcha" and frame.url == url:
            reporting_service = _widget_reporting_service(url, matches_custom_hcaptcha)
    return ChallengeFrameReading(
        vendor=shown[0][1] if shown else None,
        rendered=tuple(f"'{literal}' {round(width)}x{round(height)} px" for _, literal, _, (width, height) in shown),
        unmeasured=sum(size is None for size in sizes),
        reporting_service=reporting_service,
    )

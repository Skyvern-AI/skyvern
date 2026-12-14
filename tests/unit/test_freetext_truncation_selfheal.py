"""Generic free-text truncation self-heal and fail-closed integrity.

``input_sequentially`` sets ``text[:-TEXT_PRESS_MAX_LENGTH]`` in one atomic fill, then types the last
``TEXT_PRESS_MAX_LENGTH`` characters one at a time. A field that asynchronously resets on the ``input``
event can wipe that atomic leading fill after it lands but before/early in the per-character tail, leaving
the field holding only a short trailing suffix of the intended text. The generic free-text path detects
exactly that signature and re-enters the value with a single atomic fill, while leaving a fully-present
value (even one the field upper/lower-cased) and any autocomplete expansion untouched.

When the single refill does NOT restore the full intended value -- a field that keeps rejecting the value's
format, or a post-refill read-back that cannot be observed -- the heal fails closed: it returns a structured
``ActionFailure(FreeTextInputMismatch)`` so a persistent partial value is never reported as success and never
followed by a batched Submit. Confirmation requires full case-folded equality with the intended value, with
only the browser's deterministic CRLF/lone-CR to LF normalization accepted for textareas; the mere absence of
the loss signature is not success (SKY-13631).

Every value below is synthetic; the strings carry no meaning and exist only to exercise the length,
suffix, and case boundaries of the detector.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from skyvern.constants import TEXT_PRESS_MAX_LENGTH
from skyvern.exceptions import FreeTextInputMismatch
from skyvern.webeye.actions.handler import (
    _heal_truncated_freetext_input,
    _is_prefix_loss_truncation,
    _is_same_length_reorder,
    _static_declared_constraint_evidence,
)
from skyvern.webeye.actions.responses import ActionFailure, ActionResult
from tests.unit.conftest import make_input_element_mock

# The static retention-only check runs after an unconfirmed refill; neutralize it (return None -> UNKNOWN) in
# the fail-closed tests so they exercise the generic privacy-safe fallback with no live-field diagnostic.
_STATIC_PATCH = "skyvern.webeye.actions.handler._static_declared_constraint_evidence"

# A synthetic value comfortably longer than the split boundary; placeholder filler only.
_LONG = "lorem ipsum dolor sit amet consectetur adipiscing"


@pytest.mark.parametrize(
    "intended, rendered",
    [
        (_LONG, _LONG[-TEXT_PRESS_MAX_LENGTH:]),  # the whole typed tail survived (10 chars)
        (_LONG, _LONG[-(TEXT_PRESS_MAX_LENGTH - 1) :]),  # a leading tail char was lost too (9 chars)
        (_LONG, _LONG[-TEXT_PRESS_MAX_LENGTH:].upper()),  # the field upper-cased the surviving tail
        (_LONG, _LONG[-(TEXT_PRESS_MAX_LENGTH - 2) :].upper()),  # 8-char upper-cased tail
    ],
)
def test_prefix_loss_detected_for_trailing_suffix(intended: str, rendered: str) -> None:
    assert _is_prefix_loss_truncation(tag_name="input", intended=intended, rendered=rendered) is True


def test_prefix_loss_tail_bound_uses_raw_length_before_casefold() -> None:
    tail = "abcdefghiß"
    intended = f"leading segment{tail}"
    assert len(tail) == TEXT_PRESS_MAX_LENGTH
    assert len(tail.casefold()) > TEXT_PRESS_MAX_LENGTH
    assert _is_prefix_loss_truncation(tag_name="input", intended=intended, rendered=tail) is True


@pytest.mark.parametrize("tail", ["abc\r\ndefgh", "abcd\refghi"])
def test_prefix_loss_detected_for_browser_normalized_textarea_tail(tail: str) -> None:
    intended = f"leading segment{tail}"
    rendered = tail.replace("\r\n", "\n").replace("\r", "\n")
    assert len(tail) == TEXT_PRESS_MAX_LENGTH
    assert _is_prefix_loss_truncation(tag_name="textarea", intended=intended, rendered=rendered) is True


def test_prefix_loss_does_not_normalize_newlines_for_input() -> None:
    tail = "abc\r\ndefgh"
    intended = f"leading segment{tail}"
    rendered = tail.replace("\r\n", "\n")
    assert _is_prefix_loss_truncation(tag_name="input", intended=intended, rendered=rendered) is False


@pytest.mark.parametrize(
    "intended, rendered",
    [
        # Full value present, even if the field upper-cased it -> not a truncation.
        (_LONG, _LONG.upper()),
        # Exact echo.
        (_LONG, _LONG),
        # Autocomplete expansion (longer than intended) -> must be left alone.
        ("north market", "north market plaza, suite 200, sampleton"),
        # Short, but not a trailing suffix of the intended text.
        (_LONG, "xyz"),
        # Unreadable value -> cannot verify, no heal.
        (_LONG, None),
        # Empty read-back -> not a confident suffix match.
        (_LONG, ""),
    ],
)
def test_no_prefix_loss_for_full_autocomplete_or_unreadable(intended: str, rendered: str | None) -> None:
    assert _is_prefix_loss_truncation(tag_name="input", intended=intended, rendered=rendered) is False


def test_prefix_loss_bounded_by_press_max_length() -> None:
    intended = "zzz" + "abcdefghijk"  # 14 chars; the last 11 form a genuine suffix
    # A suffix no longer than the per-character tail is the fill-loss signature ...
    assert (
        _is_prefix_loss_truncation(tag_name="input", intended=intended, rendered=intended[-TEXT_PRESS_MAX_LENGTH:])
        is True
    )
    # ... a longer surviving suffix is not (the atomic fill can only lose the leading part).
    assert (
        _is_prefix_loss_truncation(
            tag_name="input", intended=intended, rendered=intended[-(TEXT_PRESS_MAX_LENGTH + 1) :]
        )
        is False
    )


def _assert_fails_closed(result: ActionResult | None, *, intended_length: int = len(_LONG)) -> None:
    # A persistent partial value (or unobservable post-refill read-back) must surface the structured failure
    # that the agent's default propagation uses to stop the rest of the batch -- including a queued Submit.
    assert isinstance(result, ActionFailure)
    assert result.success is False
    assert result.exception_type == "FreeTextInputMismatch"
    assert result.stop_execution_on_failure is True
    # Terminal same-batch stop: skip_remaining_actions is set so the duplicate-element-id branch cannot
    # continue into a queued Submit on the same field.
    assert result.skip_remaining_actions is True
    assert str(intended_length) in (result.exception_message or "")


async def _run_heal(
    intended: str,
    rendered: str | None,
    tag_name: str = "input",
    is_secret_value: bool = False,
    has_autocomplete_evidence: bool = False,
    input_type: str | None = None,
    maxlength: str | None = None,
) -> tuple[AsyncMock, ActionResult | None]:
    element = make_input_element_mock(element_id="EL1")
    read_back = AsyncMock(return_value=rendered)
    with (
        patch("skyvern.webeye.actions.handler.get_input_value", new=read_back),
        patch(_STATIC_PATCH, new=AsyncMock(return_value=None)),
    ):
        result = await _heal_truncated_freetext_input(
            skyvern_element=element,
            tag_name=tag_name,
            text=intended,
            is_secret_value=is_secret_value,
            has_autocomplete_evidence=has_autocomplete_evidence,
            input_type=input_type,
            maxlength=maxlength,
            engine_selection=None,
        )
    element._read_back = read_back
    return element, result


async def _run_heal_capture(
    intended: str,
    readbacks: list[str | None],
    tag_name: str = "input",
    has_autocomplete_evidence: bool = False,
    input_type: str | None = None,
    maxlength: str | None = None,
) -> tuple[AsyncMock, MagicMock, ActionResult | None]:
    element = make_input_element_mock(element_id="EL1")
    with (
        patch("skyvern.webeye.actions.handler.get_input_value", new=AsyncMock(side_effect=readbacks)),
        patch(_STATIC_PATCH, new=AsyncMock(return_value=None)),
        patch("skyvern.webeye.actions.handler.LOG") as log,
    ):
        result = await _heal_truncated_freetext_input(
            skyvern_element=element,
            tag_name=tag_name,
            text=intended,
            has_autocomplete_evidence=has_autocomplete_evidence,
            input_type=input_type,
            maxlength=maxlength,
            engine_selection=None,
        )
    return element, log, result


@pytest.mark.asyncio
async def test_heal_reenters_and_confirms_full_value_returns_no_failure() -> None:
    # Pre-fill read-back sees the truncated tail (heal fires); post-fill read-back sees the full value.
    element, log, result = await _run_heal_capture(_LONG, readbacks=[_LONG[-TEXT_PRESS_MAX_LENGTH:], _LONG])
    element.input_fill.assert_awaited_once_with(text=_LONG)
    assert log.info.call_args.kwargs["refill_confirmed"] is True
    assert result is None


@pytest.mark.asyncio
async def test_heal_reenters_raw_ten_character_casefold_expanding_tail() -> None:
    tail = "abcdefghiß"
    intended = f"leading segment{tail}"
    element, log, result = await _run_heal_capture(intended, readbacks=[tail, intended])
    element.input_fill.assert_awaited_once_with(text=intended)
    assert log.info.call_args.kwargs["refill_confirmed"] is True
    assert result is None


@pytest.mark.parametrize("tail", ["abc\r\ndefgh", "abcd\refghi"])
@pytest.mark.asyncio
async def test_heal_detects_and_confirms_browser_normalized_textarea_line_endings(tail: str) -> None:
    intended = f"leading segment{tail}"
    browser_value = intended.replace("\r\n", "\n").replace("\r", "\n")
    browser_tail = tail.replace("\r\n", "\n").replace("\r", "\n")
    element, log, result = await _run_heal_capture(
        intended,
        readbacks=[browser_tail, browser_value],
        tag_name="textarea",
    )
    element.input_fill.assert_awaited_once_with(text=intended)
    assert log.info.call_args.kwargs["refill_confirmed"] is True
    assert result is None


@pytest.mark.asyncio
async def test_heal_input_crlf_lf_mismatch_still_fails_closed() -> None:
    tail = "abcdefghij"
    intended = f"leading segment\r\n{tail}"
    element, log, result = await _run_heal_capture(
        intended,
        readbacks=[tail, intended.replace("\r\n", "\n")],
        tag_name="input",
    )
    element.input_fill.assert_awaited_once_with(text=intended)
    assert log.info.call_args.kwargs["refill_confirmed"] is False
    _assert_fails_closed(result, intended_length=len(intended))


@pytest.mark.asyncio
async def test_heal_is_noop_for_autocomplete_expansion() -> None:
    element, result = await _run_heal("north market", rendered="north market plaza, suite 200, sampleton")
    element.input_fill.assert_not_awaited()
    assert result is None


@pytest.mark.asyncio
async def test_heal_skips_short_value_ineligible_for_both_signatures_without_reading_back() -> None:
    # A short value cannot lose a prefix (not longer than the split boundary), and a non-round-trip-safe type
    # (tel) is excluded from reorder repair -- so neither signature applies and the read-back is skipped.
    short_value = "a" * TEXT_PRESS_MAX_LENGTH
    element = make_input_element_mock(element_id="EL1")
    read_back = AsyncMock(return_value="a")
    with patch("skyvern.webeye.actions.handler.get_input_value", new=read_back):
        result = await _heal_truncated_freetext_input(
            skyvern_element=element, tag_name="input", text=short_value, input_type="tel", engine_selection=None
        )
    read_back.assert_not_awaited()
    element.input_fill.assert_not_awaited()
    assert result is None


@pytest.mark.asyncio
async def test_heal_skips_non_freetext_tag() -> None:
    element, result = await _run_heal(_LONG, rendered=_LONG[-TEXT_PRESS_MAX_LENGTH:], tag_name="select")
    element.input_fill.assert_not_awaited()
    assert result is None


@pytest.mark.asyncio
async def test_heal_fails_closed_for_persistent_prefix_loss_after_refill() -> None:
    # Pre-fill and post-fill read-backs both see only the truncated tail: the field keeps rejecting the value
    # (the whole-value filter incident). The single refill cannot restore it, so the heal must fail closed.
    element, log, result = await _run_heal_capture(
        _LONG, readbacks=[_LONG[-TEXT_PRESS_MAX_LENGTH:], _LONG[-TEXT_PRESS_MAX_LENGTH:]]
    )
    element.input_fill.assert_awaited_once_with(text=_LONG)
    assert log.info.call_args.kwargs["refill_confirmed"] is False
    _assert_fails_closed(result)


@pytest.mark.asyncio
async def test_heal_fails_closed_for_empty_post_refill_value() -> None:
    # The refill did not stick (the field cleared): an empty post-refill read-back is NOT a full-value match,
    # so it must fail closed rather than be treated as "not the loss signature".
    element, log, result = await _run_heal_capture(_LONG, readbacks=[_LONG[-TEXT_PRESS_MAX_LENGTH:], ""])
    element.input_fill.assert_awaited_once_with(text=_LONG)
    assert log.info.call_args.kwargs["refill_confirmed"] is False
    _assert_fails_closed(result)


@pytest.mark.asyncio
async def test_heal_fails_closed_for_unrelated_post_refill_value() -> None:
    # An unrelated post-refill value (long enough to dodge the suffix-loss check) must still fail closed:
    # confirmation is a full case-folded match, not merely the absence of the loss signature.
    element, log, result = await _run_heal_capture(
        _LONG, readbacks=[_LONG[-TEXT_PRESS_MAX_LENGTH:], "something else entirely different"]
    )
    element.input_fill.assert_awaited_once_with(text=_LONG)
    assert log.info.call_args.kwargs["refill_confirmed"] is False
    _assert_fails_closed(result)


@pytest.mark.asyncio
async def test_heal_fails_closed_when_post_refill_readback_unobservable() -> None:
    # After the single refill, a post-refill read-back that raises leaves the value unconfirmed. It must not
    # write a second time, and -- because success cannot be observed -- it must fail closed (SKY-13631).
    element = make_input_element_mock(element_id="EL1")
    readbacks = AsyncMock(side_effect=[_LONG[-TEXT_PRESS_MAX_LENGTH:], RuntimeError("detached")])
    with (
        patch("skyvern.webeye.actions.handler.get_input_value", new=readbacks),
        patch("skyvern.webeye.actions.handler.LOG") as log,
    ):
        result = await _heal_truncated_freetext_input(
            skyvern_element=element, tag_name="input", text=_LONG, engine_selection=None
        )
    assert element.input_fill.await_count == 1
    assert log.info.call_args.kwargs["refill_confirmed"] is False
    _assert_fails_closed(result)


@pytest.mark.asyncio
async def test_heal_skips_secret_value_without_reading_back() -> None:
    # A secret that misses the dedicated verify_secret_input gate (e.g. a long token in a textarea) must not
    # be healed here: no read-back (which would log the exact length) and no rewrite of the unmasked value,
    # and therefore no failure raised from this generic path.
    element = make_input_element_mock(element_id="EL1")
    read_back = AsyncMock(return_value=_LONG[-TEXT_PRESS_MAX_LENGTH:])
    with patch("skyvern.webeye.actions.handler.get_input_value", new=read_back):
        result = await _heal_truncated_freetext_input(
            skyvern_element=element, tag_name="input", text=_LONG, is_secret_value=True, engine_selection=None
        )
    read_back.assert_not_awaited()
    element.input_fill.assert_not_awaited()
    assert result is None


@pytest.mark.asyncio
async def test_heal_does_not_fail_or_fill_when_prefill_readback_raises() -> None:
    # A pre-refill read-back that raises means truncation was never confirmed: the value could not be observed,
    # so nothing is re-entered AND the action is not failed (we only fail closed once a refill has actually run).
    element = make_input_element_mock(element_id="EL1")
    with patch("skyvern.webeye.actions.handler.get_input_value", new=AsyncMock(side_effect=RuntimeError("detached"))):
        result = await _heal_truncated_freetext_input(
            skyvern_element=element, tag_name="input", text=_LONG, engine_selection=None
        )
    element.input_fill.assert_not_awaited()
    assert result is None


@pytest.mark.asyncio
async def test_heal_does_not_fail_or_fill_when_prefill_readback_times_out() -> None:
    # The bounded pre-refill read-back caps at BROWSER_ACTION_TIMEOUT_MS; a read that never returns is abandoned
    # (no heal, no fill, no failure) rather than stalling on Playwright's 30s default.
    async def _never_returns(*args: object, **kwargs: object) -> str | None:
        await asyncio.sleep(3600)
        return None

    element = make_input_element_mock(element_id="EL1")
    with (
        patch("skyvern.webeye.actions.handler.get_input_value", new=_never_returns),
        patch("skyvern.webeye.actions.handler.settings.BROWSER_ACTION_TIMEOUT_MS", 10),
    ):
        result = await _heal_truncated_freetext_input(
            skyvern_element=element, tag_name="input", text=_LONG, engine_selection=None
        )
    element.input_fill.assert_not_awaited()
    assert result is None


def test_freetext_mismatch_message_is_privacy_safe_and_planner_actionable() -> None:
    exc = FreeTextInputMismatch(element_id="EL1", intended_length=len(_LONG))
    message = str(exc)
    # Safe metadata only: element id and a length, plus a planner-actionable hint.
    assert "EL1" in message
    assert str(len(_LONG)) in message
    assert "unlikely to succeed" in message
    # Never leak the raw value, a rendered value, rejected characters, or character-class descriptions.
    for banned in (
        _LONG,
        _LONG[-TEXT_PRESS_MAX_LENGTH:],
        "letters",
        "spaces",
        "alphabetic",
        "character class",
        "categories",
    ):
        assert banned not in message


# ---------------------------------------------------------------------------
# Static RETENTION-only fast path (the only diagnosis after a persistent mismatch; there is no live probe).
#
# After a persistent mismatch, only browser-declared constraints that affect value RETENTION are inspected on a
# non-mutating detached clone: a maxlength overflow (browser-reflected clone.maxLength + normalized value
# length) and a number input's value sanitization (valueStuck). A reliable declared violation returns a
# privacy-safe reason; anything it cannot explain -- including the incident field, which declares nothing --
# fails closed with the generic privacy-safe reason. No live-field diagnostic (clear/retype) is ever run.
# ---------------------------------------------------------------------------

_STATIC_EVAL = "skyvern.webeye.actions.handler.SkyvernFrame.evaluate"


def _declared_element(*, pattern=None, maxlength=None, type_attr=None, multiple=None, element_id="EL1"):
    attrs = {"pattern": pattern, "maxlength": maxlength, "type": type_attr, "multiple": multiple}
    el = make_input_element_mock(element_id=element_id, attrs=attrs)
    el.press_fill = AsyncMock()
    return el


async def _static(element, text, eval_result, tag="input"):
    # The browser now returns the reflected IDL type; default it to "text" (the Chromium reflection for a
    # missing/plain/unknown type) unless a test pins a specific reflected type.
    if "typeReflected" not in eval_result:
        eval_result = {**eval_result, "typeReflected": "text"}
    with patch(_STATIC_EVAL, new=AsyncMock(return_value=eval_result)) as ev:
        result = await _static_declared_constraint_evidence(skyvern_element=element, text=text, tag_name=tag)
    return result, ev


@pytest.mark.asyncio
async def test_static_evaluate_exception_returns_none() -> None:
    el = _declared_element(pattern="[A-Za-z ]{0,50}")
    with patch(_STATIC_EVAL, new=AsyncMock(side_effect=RuntimeError("frame detached"))):
        result = await _static_declared_constraint_evidence(
            skyvern_element=el, text="abc7 padded value here long", tag_name="input"
        )
    assert result is None  # evaluate failure -> generic fail-closed fallback


@pytest.mark.asyncio
async def test_static_number_maxlength_not_applied() -> None:
    # M3: maxlength must never be enforced for type=number. A valid number longer than maxlength must not be
    # statically failed on maxlength.
    el = _declared_element(type_attr="number", maxlength="2")
    result, _ = await _static(
        el,
        "123",
        {"patternMismatch": False, "typeMismatch": False, "valueStuck": True, "utf16Len": 3, "typeReflected": "number"},
    )
    assert result is None  # valid number, maxlength inapplicable to number -> no false diagnosis


@pytest.mark.asyncio
async def test_static_passes_raw_type_as_evaluate_arg_not_normalized() -> None:
    # The raw type must reach the browser verbatim (as an arg), never Python-normalized, so the detached clone
    # reflects it. A stray-whitespace/mixed-case value must appear in the arg list, not in the JS source.
    el = _declared_element(type_attr=" NuMbEr ", maxlength="10")
    _, ev = await _static(
        el,
        "a" * 20,
        {
            "patternMismatch": False,
            "typeMismatch": False,
            "valueStuck": True,
            "utf16Len": 20,
            "maxLengthReflected": 10,
            "typeReflected": "text",
        },
    )
    ev.assert_awaited_once()
    assert ev.await_args.kwargs["arg"][0] == " NuMbEr "  # raw, un-normalized (type is the first arg)
    assert " NuMbEr " not in ev.await_args.kwargs["expression"]  # never interpolated into the JS


class _HangingAttrElement(MagicMock):
    async def get_attr(self, name, mode="auto", timeout=None):
        await asyncio.sleep(5)  # longer than the whole-helper budget
        return None

    def get_frame(self):
        return MagicMock()


@pytest.mark.asyncio
async def test_static_whole_helper_timeout_returns_none() -> None:
    # M1: a hung attribute read (or evaluate) must be cancelled by the helper's own whole-run budget and
    # fall through to the generic fail-closed fallback, not hang. The failsafe wait_for would fail (not hang) the test.
    el = _HangingAttrElement()
    el.get_id.return_value = "EL1"
    with patch("skyvern.webeye.actions.handler._STATIC_PROBE_TIMEOUT_S", 0.05):
        result = await asyncio.wait_for(
            _static_declared_constraint_evidence(skyvern_element=el, text="a" * 30, tag_name="input"),
            timeout=3.0,
        )
    assert result is None


def test_static_declared_messages_are_privacy_safe() -> None:
    candidate = "abcdefghij 1234 secret-value"
    for exc in (
        FreeTextInputMismatch(element_id="EL1", intended_length=len(candidate), declared_max_length=50),
        FreeTextInputMismatch(element_id="EL1", intended_length=len(candidate), declared_constraint="pattern"),
        FreeTextInputMismatch(element_id="EL1", intended_length=len(candidate), declared_constraint="email"),
    ):
        m = str(exc).casefold()
        assert candidate.casefold() not in m
        cf = candidate.casefold()
        for i in range(len(cf) - 5):
            assert cf[i : i + 6] not in m
        assert "[a-za-z" not in m  # never the raw regex


@pytest.mark.asyncio
async def test_static_dynamic_read_error_falls_through() -> None:
    # A live (dynamic) attribute read that raises must fall through to the generic fail-closed fallback (None), not explode.
    el = _declared_element(pattern="[A-Za-z ]{0,50}")
    el.get_attr = AsyncMock(side_effect=RuntimeError("stale locator detached"))
    with patch(_STATIC_EVAL, new=AsyncMock(return_value={"patternMismatch": True})):
        result = await _static_declared_constraint_evidence(
            skyvern_element=el, text="abc7 padded value here long", tag_name="input"
        )
    assert result is None


@pytest.mark.asyncio
async def test_static_passes_raw_maxlength_as_evaluate_arg_never_interpolated() -> None:
    # The raw maxlength string must reach the browser only as an evaluate argument (so the browser parses it),
    # never spliced into the JS source. A malformed value must appear in the arg list, not the expression.
    el = _declared_element(maxlength="1_0")
    _, ev = await _static(
        el,
        "a" * 20,
        {"patternMismatch": False, "typeMismatch": False, "valueStuck": True, "utf16Len": 20, "maxLengthReflected": 1},
    )
    ev.assert_awaited_once()
    kwargs = ev.await_args.kwargs
    assert "1_0" in kwargs["arg"]  # raw maxlength passed as an argument
    assert "1_0" not in kwargs["expression"]  # never interpolated into the JS source


@pytest.mark.asyncio
async def test_heal_static_declared_reason_halts_batch_without_live_probe() -> None:
    element = make_input_element_mock(element_id="EL1")
    tail = _LONG[-TEXT_PRESS_MAX_LENGTH:]
    static_failure = FreeTextInputMismatch(element_id="EL1", intended_length=len(_LONG), declared_max_length=50)
    with (
        patch("skyvern.webeye.actions.handler.get_input_value", new=AsyncMock(side_effect=[tail, tail])),
        patch(_STATIC_PATCH, new=AsyncMock(return_value=static_failure)) as static,
    ):
        result = await _heal_truncated_freetext_input(
            skyvern_element=element, tag_name="input", text=_LONG, engine_selection=None
        )
    static.assert_awaited_once()
    element.press_fill.assert_not_called()  # no live-field diagnostic
    assert isinstance(result, ActionFailure)
    assert result.exception_type == "FreeTextInputMismatch"
    assert result.stop_execution_on_failure is True
    assert result.skip_remaining_actions is True
    assert "maximum length of 50 UTF-16 code units" in (result.exception_message or "")


# --------------------------------------------------------------------------- #
# Same-length reorder repair — the single heal call also repairs a strict same-length permutation on a
# round-trip-safe input, gated on no autocomplete evidence. A markerless option-only autocomplete (one that
# surfaces options without a structural aria-autocomplete/combobox marker) is not distinguishable at this
# read-back seam, so the strict permutation signature is what keeps that rare case narrow.
# --------------------------------------------------------------------------- #
_R_INTENDED = "abcdef"
_R_REORDER = "fabcde"  # same length, same multiset, not equal -> strict reorder signature


@pytest.mark.parametrize(
    "intended, rendered, expected",
    [
        (_LONG, _LONG[1:] + _LONG[:1], True),  # rotation
        (_LONG, _LONG[::-1], True),  # reversal
        (_R_INTENDED, _R_REORDER, True),  # short rotation
        ("AbcDef", "FEDCAB", True),  # casefold before compare
        (_R_INTENDED, _R_INTENDED, False),  # exact echo
        (_LONG, _LONG.upper(), False),  # case-only
        (_R_INTENDED, "abcdefg", False),  # different length (expansion)
        (_R_INTENDED, "abcde", False),  # different length (truncation)
        (_R_INTENDED, "abcdeg", False),  # same length, different multiset (arbitrary mismatch)
        (_R_INTENDED, "", False),  # empty
        (_R_INTENDED, None, False),  # unobservable
    ],
)
def test_is_same_length_reorder_predicate(intended: str, rendered: str | None, expected: bool) -> None:
    assert _is_same_length_reorder(tag_name="input", intended=intended, rendered=rendered) is expected


def test_is_same_length_reorder_textarea_normalizes_newlines() -> None:
    # After the permitted CRLF/CR->LF normalization the value is fully present -> not a reorder.
    assert _is_same_length_reorder(tag_name="textarea", intended="ab\r\ncd", rendered="ab\ncd") is False


@pytest.mark.asyncio
async def test_reorder_repair_heals_and_continues() -> None:
    # No autocomplete evidence + a same-length reorder read-back -> one atomic refill, exact confirm, then the
    # existing helper contract: return None so the caller continues normally.
    element, log, result = await _run_heal_capture(_R_INTENDED, readbacks=[_R_REORDER, _R_INTENDED], input_type="text")
    element.input_fill.assert_awaited_once_with(text=_R_INTENDED)
    assert log.info.call_args.kwargs["refill_confirmed"] is True
    assert result is None


@pytest.mark.asyncio
async def test_reorder_repair_fail_closed_on_persistent_reorder() -> None:
    element, log, result = await _run_heal_capture(_R_INTENDED, readbacks=[_R_REORDER, _R_REORDER], input_type="text")
    element.input_fill.assert_awaited_once_with(text=_R_INTENDED)
    assert log.info.call_args.kwargs["refill_confirmed"] is False
    _assert_fails_closed(result, intended_length=len(_R_INTENDED))


@pytest.mark.asyncio
async def test_reorder_repair_skips_when_autocomplete_evidence_present() -> None:
    element, result = await _run_heal(
        _R_INTENDED, rendered=_R_REORDER, has_autocomplete_evidence=True, input_type="text"
    )
    element._read_back.assert_not_awaited()  # gated out before any read-back
    element.input_fill.assert_not_awaited()
    assert result is None


@pytest.mark.asyncio
async def test_reorder_repair_skips_non_reorder_mismatch() -> None:
    # Arbitrary (different-multiset) mismatch must not refill.
    element, result = await _run_heal(_R_INTENDED, rendered="abcdeg", input_type="text")
    element.input_fill.assert_not_awaited()
    assert result is None


@pytest.mark.parametrize("input_type", ["number", "date", "datetime-local", "time", "tel"])
@pytest.mark.asyncio
async def test_reorder_repair_skips_ineligible_input_types(input_type: str) -> None:
    element, result = await _run_heal(_R_INTENDED, rendered=_R_REORDER, input_type=input_type)
    element._read_back.assert_not_awaited()
    element.input_fill.assert_not_awaited()
    assert result is None


@pytest.mark.asyncio
async def test_reorder_repair_skips_maxlength_truncating() -> None:
    element, result = await _run_heal(_R_INTENDED, rendered=_R_REORDER, input_type="text", maxlength="3")
    element._read_back.assert_not_awaited()
    element.input_fill.assert_not_awaited()
    assert result is None


@pytest.mark.asyncio
async def test_reorder_repair_skips_secret_value() -> None:
    element, result = await _run_heal(_R_INTENDED, rendered=_R_REORDER, input_type="text", is_secret_value=True)
    element._read_back.assert_not_awaited()
    element.input_fill.assert_not_awaited()
    assert result is None


@pytest.mark.parametrize("input_type", ["", "text", "search", "url", "email", "password"])
@pytest.mark.asyncio
async def test_reorder_repair_eligible_exact_value_types(input_type: str) -> None:
    element, log, result = await _run_heal_capture(
        _R_INTENDED, readbacks=[_R_REORDER, _R_INTENDED], input_type=input_type
    )
    element.input_fill.assert_awaited_once_with(text=_R_INTENDED)
    assert result is None


@pytest.mark.asyncio
async def test_reorder_repair_eligible_textarea() -> None:
    element, log, result = await _run_heal_capture(
        _R_INTENDED, readbacks=[_R_REORDER, _R_INTENDED], tag_name="textarea", input_type=""
    )
    element.input_fill.assert_awaited_once_with(text=_R_INTENDED)
    assert result is None


@pytest.mark.asyncio
async def test_single_call_evaluates_both_prefix_loss_and_reorder() -> None:
    # The one heal call after input_sequentially evaluates BOTH signatures: a long round-trip-safe value whose
    # read-back is a same-length permutation (not a lost-prefix suffix) is still detected and repaired.
    element, log, result = await _run_heal_capture(_LONG, readbacks=[_LONG[1:] + _LONG[:1], _LONG], input_type="text")
    element.input_fill.assert_awaited_once_with(text=_LONG)
    assert log.info.call_args.kwargs["refill_confirmed"] is True
    assert result is None

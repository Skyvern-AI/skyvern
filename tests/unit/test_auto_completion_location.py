"""Tests for the location auto-completion fast-path optimisation.

When the user types an address into a location field and exactly one autocomplete
suggestion appears, we skip the LLM call and click the suggestion directly.
"""

from __future__ import annotations

import copy
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from skyvern.constants import SKYVERN_ID_ATTR
from skyvern.exceptions import (
    InvalidElementForTextInput,
)
from skyvern.forge.sdk.models import StepStatus
from skyvern.webeye.actions.actions import InputOrSelectContext
from skyvern.webeye.actions.handler import (
    AutoCompletionResult,
    _reset_autocomplete_for_llm_fallback,
    choose_auto_completion_dropdown,
)
from skyvern.webeye.actions.responses import ActionFailure, ActionSuccess
from tests.unit.helpers import make_organization, make_step, make_task

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_NOW = datetime.now(UTC)
_ORG = make_organization(_NOW)
_TASK = make_task(_NOW, _ORG, navigation_payload={"address": "123 Main St"})
_STEP = make_step(_NOW, _TASK, step_id="stp-1", status=StepStatus.created, order=0, output=None)

SINGLE_ELEMENT = [{"id": "AAAA", "tag": "div", "text": "123 Main St, Springfield, IL"}]


def _make_location_context(**overrides: object) -> InputOrSelectContext:
    defaults = {
        "field": "Address",
        "is_location_input": True,
        "is_search_bar": False,
    }
    defaults.update(overrides)
    return InputOrSelectContext(**defaults)


def _make_non_location_context(**overrides: object) -> InputOrSelectContext:
    defaults = {
        "field": "Search",
        "is_location_input": False,
        "is_search_bar": False,
    }
    defaults.update(overrides)
    return InputOrSelectContext(**defaults)


def _mock_skyvern_element(frame: MagicMock | None = None) -> MagicMock:
    """Return a mock SkyvernElement whose helpers are async-safe."""
    el = MagicMock()
    el.get_id.return_value = "elem-1"
    el.get_frame.return_value = frame or _mock_frame()
    el.get_frame_id.return_value = "frame-1"
    el.is_interactable.return_value = True
    el.press_fill = AsyncMock()
    el.input_clear = AsyncMock()
    el.is_visible = AsyncMock(return_value=True)
    el.get_element_handler = AsyncMock(return_value=MagicMock())
    return el


def _mock_frame(locator_count: int = 1) -> MagicMock:
    """Return a mock Playwright Frame with a configurable locator."""
    frame = MagicMock()
    locator = MagicMock()
    locator.count = AsyncMock(return_value=locator_count)
    locator.click = AsyncMock()
    frame.locator.return_value = locator
    return frame


def _mock_incremental_scrape(elements: list[dict]) -> MagicMock:
    """Return a mock IncrementalScrapePage that yields *elements*."""
    inc = MagicMock()
    inc.start_listen_dom_increment = AsyncMock()
    inc.stop_listen_dom_increment = AsyncMock()
    inc.get_incremental_element_tree = AsyncMock(return_value=copy.deepcopy(elements))
    inc.build_html_tree.return_value = "<div>mocked</div>"
    return inc


# ---------------------------------------------------------------------------
# Tests for choose_auto_completion_dropdown
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_location_single_option_skips_llm() -> None:
    """When is_location_input=True and exactly 1 option appears, the LLM must NOT be called."""
    frame = _mock_frame(locator_count=1)
    skyvern_el = _mock_skyvern_element(frame)
    inc_scrape = _mock_incremental_scrape(SINGLE_ELEMENT)

    with (
        patch(
            "skyvern.webeye.actions.handler.SkyvernFrame.create_instance",
            new=AsyncMock(return_value=MagicMock(safe_wait_for_animation_end=AsyncMock())),
        ),
        patch(
            "skyvern.webeye.actions.handler.IncrementalScrapePage",
            return_value=inc_scrape,
        ),
        patch("skyvern.webeye.actions.handler.app") as mock_app,
    ):
        mock_app.AUTO_COMPLETION_LLM_API_HANDLER = AsyncMock()

        result = await choose_auto_completion_dropdown(
            context=_make_location_context(),
            page=MagicMock(),
            scraped_page=MagicMock(),
            dom=MagicMock(),
            text="123 Main St",
            skyvern_element=skyvern_el,
            step=_STEP,
            task=_TASK,
            is_secret_value=False,
            is_location_input=True,
        )

        # The LLM should never have been called
        mock_app.AUTO_COMPLETION_LLM_API_HANDLER.assert_not_called()

        # The locator should have been clicked
        frame.locator.assert_called_with(f'[{SKYVERN_ID_ATTR}="AAAA"]')
        frame.locator.return_value.click.assert_awaited_once()

        # Result should indicate success
        assert isinstance(result.action_result, ActionSuccess)


@pytest.mark.asyncio
async def test_location_fast_path_returns_action_success() -> None:
    """The fast-path must set action_result to ActionSuccess on the result object."""
    frame = _mock_frame(locator_count=1)
    skyvern_el = _mock_skyvern_element(frame)
    inc_scrape = _mock_incremental_scrape(SINGLE_ELEMENT)

    with (
        patch(
            "skyvern.webeye.actions.handler.SkyvernFrame.create_instance",
            new=AsyncMock(return_value=MagicMock(safe_wait_for_animation_end=AsyncMock())),
        ),
        patch(
            "skyvern.webeye.actions.handler.IncrementalScrapePage",
            return_value=inc_scrape,
        ),
        patch("skyvern.webeye.actions.handler.app") as mock_app,
    ):
        mock_app.AUTO_COMPLETION_LLM_API_HANDLER = AsyncMock()

        result = await choose_auto_completion_dropdown(
            context=_make_location_context(),
            page=MagicMock(),
            scraped_page=MagicMock(),
            dom=MagicMock(),
            text="123 Main St",
            skyvern_element=skyvern_el,
            step=_STEP,
            task=_TASK,
            is_secret_value=False,
            is_location_input=True,
        )

        assert isinstance(result, AutoCompletionResult)
        assert isinstance(result.action_result, ActionSuccess)


@pytest.mark.asyncio
async def test_dropdown_cleanup_clear_failure_does_not_clobber_result() -> None:
    """SKY-14330: the finally block's best-effort clear of the probe text must not let its
    own failure (e.g. InvalidElementForTextInput, a real Playwright guard when the live node
    no longer matches the scraped tag) replace the ActionFailure the try/except already
    produced -- every other input_clear() call site in this file already guards this way."""
    frame = _mock_frame(locator_count=1)
    skyvern_el = _mock_skyvern_element(frame)
    skyvern_el.press_fill = AsyncMock(side_effect=RuntimeError("press_fill boom"))
    skyvern_el.input_clear = AsyncMock(side_effect=InvalidElementForTextInput(element_id="elem-1", tag_name="button"))
    inc_scrape = _mock_incremental_scrape([])

    with (
        patch(
            "skyvern.webeye.actions.handler.SkyvernFrame.create_instance",
            new=AsyncMock(return_value=MagicMock(safe_wait_for_animation_end=AsyncMock())),
        ),
        patch(
            "skyvern.webeye.actions.handler.IncrementalScrapePage",
            return_value=inc_scrape,
        ),
    ):
        result = await choose_auto_completion_dropdown(
            context=_make_non_location_context(),
            page=MagicMock(),
            scraped_page=MagicMock(),
            dom=MagicMock(),
            text="foo",
            skyvern_element=skyvern_el,
            step=_STEP,
            task=_TASK,
            is_secret_value=False,
        )

    skyvern_el.input_clear.assert_awaited_once()
    assert isinstance(result.action_result, ActionFailure)
    assert result.action_result.exception_type == "RuntimeError"
    assert "press_fill boom" in (result.action_result.exception_message or "")


# ---------------------------------------------------------------------------
# Tests for input_or_auto_complete_input flag propagation
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Integration tests: options that don't contain the input fall through to LLM
# ---------------------------------------------------------------------------

NO_RESULT_ELEMENTS = [{"id": "AAAA", "tag": "div", "text": "No results"}]
UNRELATED_ELEMENTS = [{"id": "AAAA", "tag": "div", "text": "Something completely different"}]
DETERMINISTIC_ELEMENTS = [
    {"id": "AAAA", "tagName": "li", "attributes": {"role": "option"}, "text": "San Francisco, California"},
    {"id": "AAAB", "tagName": "li", "attributes": {"role": "option"}, "text": "Oakland, California"},
]


def _mock_autocomplete_input(
    *,
    selected_value: str,
    option_identity: dict[str, object] | None = None,
) -> tuple[MagicMock, MagicMock, MagicMock, MagicMock]:
    frame = MagicMock()
    option_locator = MagicMock()
    option_locator.count = AsyncMock(return_value=1)
    option_locator.element_handle = AsyncMock(return_value=MagicMock())
    option_locator.click = AsyncMock()
    frame.locator.return_value = option_locator

    input_locator = MagicMock()
    input_locator.input_value = AsyncMock(return_value=selected_value)

    skyvern_el = _mock_skyvern_element(frame)
    skyvern_el.get_locator.return_value = input_locator
    skyvern_el.get_tag_name.return_value = "input"
    skyvern_el.press_key = AsyncMock()

    skyvern_frame = MagicMock(safe_wait_for_animation_end=AsyncMock())
    skyvern_frame.read_autocomplete_option_identity = AsyncMock(
        return_value=option_identity or {"index": 1, "label": selected_value}
    )
    return frame, option_locator, skyvern_el, skyvern_frame


@pytest.mark.asyncio
async def test_location_no_results_option_falls_through_to_llm() -> None:
    """When the single option doesn't contain the input text, fall through to LLM."""
    frame = _mock_frame(locator_count=1)
    skyvern_el = _mock_skyvern_element(frame)
    inc_scrape = _mock_incremental_scrape(NO_RESULT_ELEMENTS)

    llm_response = {
        "auto_completion_attempt": False,
        "relevance_float": 0.0,
        "id": "",
        "direct_searching": True,
        "reasoning": "No results shown",
    }

    with (
        patch(
            "skyvern.webeye.actions.handler.SkyvernFrame.create_instance",
            new=AsyncMock(return_value=MagicMock(safe_wait_for_animation_end=AsyncMock())),
        ),
        patch(
            "skyvern.webeye.actions.handler.IncrementalScrapePage",
            return_value=inc_scrape,
        ),
        patch("skyvern.webeye.actions.handler.app") as mock_app,
        patch("skyvern.webeye.actions.handler.prompt_engine") as mock_prompt,
        patch("skyvern.webeye.actions.handler.skyvern_context") as mock_ctx,
    ):
        mock_app.AUTO_COMPLETION_LLM_API_HANDLER = AsyncMock(return_value=llm_response)
        mock_app.AGENT_FUNCTION = MagicMock()
        mock_prompt.load_prompt.return_value = "mocked prompt"
        mock_ctx.ensure_context.return_value = MagicMock(tz_info=UTC)

        await choose_auto_completion_dropdown(
            context=_make_location_context(),
            page=MagicMock(),
            scraped_page=MagicMock(),
            dom=MagicMock(),
            text="123 Main St",
            skyvern_element=skyvern_el,
            step=_STEP,
            task=_TASK,
            is_secret_value=False,
            is_location_input=True,
        )

        # LLM should be called because "No results" doesn't contain "123 Main St"
        mock_app.AUTO_COMPLETION_LLM_API_HANDLER.assert_awaited_once()


@pytest.mark.asyncio
async def test_location_unrelated_option_falls_through_to_llm() -> None:
    """When the single option doesn't contain the input text, fall through to LLM."""
    frame = _mock_frame(locator_count=1)
    skyvern_el = _mock_skyvern_element(frame)
    inc_scrape = _mock_incremental_scrape(UNRELATED_ELEMENTS)

    llm_response = {
        "auto_completion_attempt": True,
        "relevance_float": 0.5,
        "id": "AAAA",
        "direct_searching": False,
        "reasoning": "Only option available",
    }

    with (
        patch(
            "skyvern.webeye.actions.handler.SkyvernFrame.create_instance",
            new=AsyncMock(return_value=MagicMock(safe_wait_for_animation_end=AsyncMock())),
        ),
        patch(
            "skyvern.webeye.actions.handler.IncrementalScrapePage",
            return_value=inc_scrape,
        ),
        patch("skyvern.webeye.actions.handler.app") as mock_app,
        patch("skyvern.webeye.actions.handler.prompt_engine") as mock_prompt,
        patch("skyvern.webeye.actions.handler.skyvern_context") as mock_ctx,
    ):
        mock_app.AUTO_COMPLETION_LLM_API_HANDLER = AsyncMock(return_value=llm_response)
        mock_app.AGENT_FUNCTION = MagicMock()
        mock_prompt.load_prompt.return_value = "mocked prompt"
        mock_ctx.ensure_context.return_value = MagicMock(tz_info=UTC)

        await choose_auto_completion_dropdown(
            context=_make_location_context(),
            page=MagicMock(),
            scraped_page=MagicMock(),
            dom=MagicMock(),
            text="123 Main St",
            skyvern_element=skyvern_el,
            step=_STEP,
            task=_TASK,
            is_secret_value=False,
            is_location_input=True,
        )

        # LLM should be called because option doesn't contain the input
        mock_app.AUTO_COMPLETION_LLM_API_HANDLER.assert_awaited_once()


@pytest.mark.asyncio
async def test_collapse_autocomplete_readback_mismatch_falls_back_to_llm() -> None:
    """A deterministic click is not accepted when the input read-back is not the matched label."""
    _frame, option_locator, skyvern_el, skyvern_frame_mock = _mock_autocomplete_input(
        selected_value="Wrong city",
        option_identity={"index": 1, "label": "Oakland, California"},
    )
    events: list[str] = []
    skyvern_el.input_clear = AsyncMock(side_effect=lambda: events.append("clear"))
    skyvern_el.press_fill = AsyncMock(side_effect=lambda value: events.append(f"fill:{value}"))
    skyvern_el.press_key = AsyncMock()
    initial_scrape = _mock_incremental_scrape(DETERMINISTIC_ELEMENTS)
    initial_scrape.build_html_tree.return_value = "<div>stale options</div>"
    fallback_scrape = _mock_incremental_scrape(
        [{"id": "AAAB", "tagName": "li", "attributes": {"role": "option"}, "text": "Oakland, California"}]
    )
    fallback_scrape.build_html_tree.return_value = "<div>fresh options</div>"

    llm_response = {
        "auto_completion_attempt": False,
        "relevance_float": 0.0,
        "id": "",
        "direct_searching": True,
        "reasoning": "Read-back mismatch",
    }

    with (
        patch(
            "skyvern.webeye.actions.handler.SkyvernFrame.create_instance",
            new=AsyncMock(return_value=skyvern_frame_mock),
        ),
        patch(
            "skyvern.webeye.actions.handler.IncrementalScrapePage",
            side_effect=[initial_scrape, fallback_scrape],
        ) as scrape_factory,
        patch("skyvern.webeye.actions.handler.app") as mock_app,
        patch("skyvern.webeye.actions.handler.prompt_engine") as mock_prompt,
        patch("skyvern.webeye.actions.handler.skyvern_context") as mock_ctx,
    ):

        async def _llm_handler(**_: object) -> dict[str, object]:
            events.append("llm")
            return llm_response

        mock_app.AUTO_COMPLETION_LLM_API_HANDLER = AsyncMock(side_effect=_llm_handler)
        mock_app.AGENT_FUNCTION = MagicMock()
        mock_prompt.load_prompt.return_value = "mocked prompt"
        mock_ctx.ensure_context.return_value = MagicMock(tz_info=UTC)

        await choose_auto_completion_dropdown(
            context=_make_non_location_context(field="Current location"),
            page=MagicMock(),
            scraped_page=MagicMock(),
            dom=MagicMock(),
            text="Oakland, California",
            skyvern_element=skyvern_el,
            step=_STEP,
            task=_TASK,
            is_secret_value=False,
            collapse_autocomplete_fanout_enabled=True,
        )

        option_locator.click.assert_awaited_once()
        assert scrape_factory.call_count == 2
        skyvern_el.input_clear.assert_awaited_once()
        assert skyvern_el.press_fill.await_count == 2
        assert events == ["fill:Oakland, California", "clear", "fill:Oakland, California", "llm"]
        assert mock_prompt.load_prompt.call_args.kwargs["elements"] == "<div>fresh options</div>"
        mock_app.AUTO_COMPLETION_LLM_API_HANDLER.assert_awaited_once()
        skyvern_el.press_key.assert_awaited_once_with("Enter")


@pytest.mark.asyncio
async def test_reset_autocomplete_empty_incremental_rescrapes_page_elements() -> None:
    """Empty reset increments fall back to a full page scrape for fresh interactable options."""
    current_scrape = MagicMock(stop_listen_dom_increment=AsyncMock())
    fallback_scrape = _mock_incremental_scrape([])
    skyvern_el = _mock_skyvern_element()
    skyvern_frame = MagicMock(safe_wait_for_animation_end=AsyncMock())
    fresh_element = {"id": "FRESH", "tagName": "li", "attributes": {"role": "option"}, "text": "Oakland"}

    scraped_page = MagicMock()
    scraped_page.id_to_css_dict = {"OLD": "[data-skyvern-id='OLD']"}
    scraped_after_open = MagicMock()
    scraped_after_open.id_to_css_dict = {
        "OLD": "[data-skyvern-id='OLD']",
        "FRESH": "[data-skyvern-id='FRESH']",
    }
    scraped_after_open.id_to_element_dict = {"FRESH": fresh_element}
    scraped_after_open.build_element_tree.return_value = "<div>fresh page scrape</div>"
    scraped_page.generate_scraped_page_without_screenshots = AsyncMock(return_value=scraped_after_open)

    interactable = MagicMock()
    interactable.is_interactable.return_value = True
    dom_after_open = MagicMock()
    dom_after_open.get_skyvern_element_by_id = AsyncMock(return_value=interactable)

    with (
        patch("skyvern.webeye.actions.handler.IncrementalScrapePage", return_value=fallback_scrape) as scrape_factory,
        patch("skyvern.webeye.actions.handler.DomUtil", return_value=dom_after_open),
    ):
        (
            returned_scrape,
            fallback_elements,
            cleaned_elements,
            html,
            new_element_ids,
        ) = await _reset_autocomplete_for_llm_fallback(
            current_incremental_scraped=current_scrape,
            skyvern_frame=skyvern_frame,
            skyvern_element=skyvern_el,
            page=MagicMock(),
            scraped_page=scraped_page,
            dom=MagicMock(),
            text="Oakland",
            task=_TASK,
            step=_STEP,
        )

    current_scrape.stop_listen_dom_increment.assert_awaited_once()
    skyvern_el.input_clear.assert_awaited_once()
    skyvern_el.press_fill.assert_awaited_once_with("Oakland")
    skyvern_frame.safe_wait_for_animation_end.assert_awaited_once()
    scrape_factory.assert_called_once_with(skyvern_frame=skyvern_frame, engine_selection=None)
    fallback_scrape.get_incremental_element_tree.assert_awaited_once()
    scraped_page.generate_scraped_page_without_screenshots.assert_awaited_once()
    dom_after_open.get_skyvern_element_by_id.assert_awaited_once_with("FRESH")
    assert returned_scrape is fallback_scrape
    assert fallback_elements == [fresh_element]
    assert cleaned_elements == [fresh_element]
    assert html == "<div>fresh page scrape</div>"
    assert new_element_ids == ["FRESH"]

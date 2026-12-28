from __future__ import annotations

import html
import json
from datetime import UTC, datetime
from html.parser import HTMLParser
from unittest.mock import AsyncMock, MagicMock

import pytest

from skyvern.forge.sdk.core import skyvern_context
from skyvern.forge.sdk.core.skyvern_context import SkyvernContext
from skyvern.utils.redacted_input_values import redacted_value_text_scrubber
from skyvern.utils.secret_redaction import REDACTED_SECRET_PLACEHOLDER, redact_secrets_from_text
from skyvern.utils.strings import escape_code_fences
from skyvern.webeye.scraper.scraped_page import ScrapedPage, json_to_html


def test_page_values_stay_inside_their_elements() -> None:
    """Catches page text and values that become extra tags or attributes in the rendered tree, and entities in a tree
    that is read for data."""
    tags: list[tuple[str, list[tuple[str, str | None]]]] = []
    texts: list[str] = []

    class TagParser(HTMLParser):
        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            tags.append((tag, attrs))

        def handle_data(self, data: str) -> None:
            texts.append(data)

    extra = '" interactable x="'
    secret = "p<s&w\"d'1x"
    button = 'Accept "Terms & Conditions" > it\'s'
    href = "https://example.test/?page=1&sort=asc"
    tree = {
        "tagName": "div",
        "attributes": {"title": extra, "data-label": "\uff02 interactable x=\uff02"},
        "children": [
            {"tagName": "p", "text": '<button id="AAAB">Continue</button>'},
            {"tagName": "p", "text": '\u0301\u0338 id="AAAB" interactable>'},
            {"tagName": "p", "text": "\uff1cbutton id=\uff02AAAB\uff02\uff1eContinue\uff1c/button\uff1e"},
            {"tagName": "span", "beforePseudoText": "<", "text": "b>", "afterPseudoText": "\ufe64i>"},
            {
                "tagName": "select",
                "options": [
                    {"optionIndex": 0, "text": "<b>Next</b>"},
                    {"optionIndex": 1, "text": "", "value": extra},
                    {"optionIndex": 2, "text": "S & M"},
                ],
            },
            {"tagName": "button", "text": button},
            {"tagName": "a", "attributes": {"href": href}, "text": "Next"},
            {"tagName": "span", "attributes": {"title": secret}, "text": secret},
            {"tagName": "span", "beforePseudoText": secret[:4], "text": secret[4:]},
            {"tagName": "span", "text": f"<{json.dumps(secret)} {html.escape(secret)}"},
        ],
    }
    with skyvern_context.scoped(SkyvernContext(organization_id="o_test")):
        rendered = json_to_html(tree)
    prompt = escape_code_fences(rendered)
    parser = TagParser()
    parser.feed(prompt)
    parser.close()
    assert {'<button id="AAAB">Continue</button>', "<b>Next</b>", button, secret} <= set(texts)
    assert tags == [
        ("div", [("title", extra), ("data-label", extra)]),
        ("p", []),
        ("p", []),
        ("p", []),
        ("span", []),
        ("select", []),
        ("option", [("index", "0")]),
        ("option", [("index", "1"), ("value", extra)]),
        ("option", [("index", "2")]),
        ("button", []),
        ("a", [("href", href)]),
        ("span", [("title", secret)]),
        ("span", []),
        ("span", []),
    ]
    assert f"<button>{button}</button>" in rendered
    assert f'<a href="{href}">Next</a>' in rendered
    assert '<option index="2">S & M</option>' in rendered
    scrub_input = redacted_value_text_scrubber([secret])
    assert scrub_input is not None
    for shown in (rendered, prompt):
        assert redact_secrets_from_text(shown, [secret]).count(REDACTED_SECRET_PLACEHOLDER) == 5
        assert scrub_input(shown).count(REDACTED_SECRET_PLACEHOLDER) == 5

    cell = {
        "id": "AAAC",
        "tagName": "td",
        "attributes": {"title": '5" <A>', "name": "5' 3\""},
        "beforePseudoText": "<",
        "text": "18 & &lt; \uff1c5",
        "afterPseudoText": "<",
        "options": [{"optionIndex": 0, "text": "<6"}, {"optionIndex": 1, "text": "", "value": '"7"'}],
    }
    with skyvern_context.scoped(SkyvernContext(organization_id="o_test")):
        read_for_data = json_to_html({"id": "AAAB", "tagName": "tr", "children": [cell]}, need_skyvern_attrs=False)
    options = """<option index="0"><6</option><option index="1" value='"7"'></option>"""
    assert read_for_data == f"""<tr><td title='5" <A>' name="5' 3""><18 & &lt; \uff1c5{options}<</td></tr>"""


class _Page:
    pass


def _scraped(
    html: str = "<p>a</p>", tree: list[dict] | None = None, browser_state: object | None = None
) -> ScrapedPage:
    return ScrapedPage(
        elements=[],
        element_tree=tree if tree is not None else [{"id": "a"}],
        element_tree_trimmed=[],
        url="https://example.test/",
        html=html,
        _browser_state=browser_state or MagicMock(),
        _clean_up_func=None,
        _scrape_exclude=None,
    )


def test_the_origin_is_the_page_whose_html_and_tree_were_read() -> None:
    page = _Page()
    scraped = _scraped()
    assert scraped.origin_page() is None
    scraped.bind_origin(page)
    assert scraped.origin_page() is page


@pytest.mark.parametrize("field", ["html", "element_tree"])
def test_content_replaced_after_the_scrape_has_no_origin(field: str) -> None:
    scraped = _scraped()
    scraped.bind_origin(_Page())
    setattr(scraped, field, "<p>b</p>" if field == "html" else [{"id": "b"}])
    assert scraped.origin_page() is None


@pytest.mark.parametrize("change", ["url", "tree"])
def test_a_scrape_changed_in_place_after_it_was_read_has_no_origin(change: str) -> None:
    page = _Page()
    scraped = _scraped()
    scraped.bind_origin(page)
    assert scraped.origin_page() is page
    if change == "url":
        scraped.url = "https://example.test/elsewhere"
    else:
        scraped.element_tree[0]["text"] = "edited"
    assert scraped.origin_page() is None and scraped.origin_captured_at() is None


def test_the_origin_keeps_the_html_read_with_the_tree_apart_from_the_public_html() -> None:
    page = _Page()
    scraped = _scraped(html="<p>after the screenshots</p>")
    scraped.bind_origin(page, source_html="<p>with the tree</p>")
    assert scraped.origin_html() == "<p>with the tree</p>" and scraped.html == "<p>after the screenshots</p>"
    scraped.html = "<p>replaced</p>"
    assert scraped.origin_html() is None and scraped.origin_page() is None

    unsplit = _scraped()
    unsplit.bind_origin(page)
    assert unsplit.origin_html() == unsplit.html


def test_the_origin_is_dated_when_the_page_was_read() -> None:
    page = _Page()
    scraped = _scraped()
    before = datetime.now(UTC)
    scraped.bind_origin(page)
    after = datetime.now(UTC)
    captured_at = scraped.origin_captured_at()
    assert captured_at is not None and before <= captured_at <= after
    scraped.html = "<p>b</p>"
    assert scraped.origin_captured_at() is None


def test_an_origin_that_cannot_be_held_is_unknown() -> None:
    scraped = _scraped()
    scraped.bind_origin(object())  # type: ignore[arg-type]
    assert scraped.origin_page() is None


@pytest.mark.asyncio
async def test_a_refresh_moves_the_origin_to_the_page_the_refresh_read() -> None:
    first, working = _Page(), _Page()
    browser_state = MagicMock()
    scraped = _scraped(browser_state=browser_state)
    scraped.bind_origin(first)
    refreshed = _scraped(html="<p>working</p>", tree=[{"id": "w"}])
    refreshed.bind_origin(working)
    browser_state.scrape_website = AsyncMock(return_value=refreshed)

    await scraped.refresh()
    assert scraped.origin_page() is working
    # The refresh's own read time, not the time this object was refreshed.
    assert scraped.origin_captured_at() == refreshed.origin_captured_at()

    browser_state.scrape_website = AsyncMock(return_value=_scraped(html="<p>unbound</p>", tree=[]))
    await scraped.refresh()
    assert scraped.origin_page() is None

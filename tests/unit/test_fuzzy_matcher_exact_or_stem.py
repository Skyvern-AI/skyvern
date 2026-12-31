from __future__ import annotations

from collections.abc import Callable

import pytest

from skyvern.core.script_generations.fuzzy_matcher import (
    match_option,
    match_option_exact_or_stem,
    match_option_exact_or_stem_with_tier,
)


@pytest.mark.parametrize(
    ("matcher", "candidate", "options", "expected"),
    [
        (match_option_exact_or_stem, "United States", ["Canada", "United States"], 1),
        (match_option_exact_or_stem, "united states", ["Canada", "United States"], 1),
        (match_option_exact_or_stem, "O'Reilly", ["O'Reilly Auto", "OReilly"], 1),
        (match_option_exact_or_stem, "Bachelor's Degree", ["Bachelor's Degree - Old", "Bachelor\u2019s Degree"], 1),
        (match_option_exact_or_stem, "Departments", ["Department", "Role"], 0),
        (match_option_exact_or_stem, "bachelors", ["Bachelor", "Master"], 0),
        (match_option, "Master Degree", ["Bachelor\u2019s Degree", "Master\u2019s Degree"], 1),
    ],
)
def test_returns_the_option_that_names_the_value(
    matcher: Callable[[str, list[str]], int | None], candidate: str, options: list[str], expected: int
) -> None:
    assert matcher(candidate, options) == expected


@pytest.mark.parametrize(
    ("candidate", "options"),
    [
        ("", ["United States"]),
        ("United States", []),
        ("United States", ["United States", "United States"]),
        ("Senior", ["Senior Vice President", "Associate"]),
        ("New York", ["New York City", "New Hampshire"]),
        ("us", ["use", "user"]),
        ("offices", ["office", "Office"]),
    ],
)
def test_returns_none_when_not_safely_resolvable(candidate: str, options: list[str]) -> None:
    assert match_option_exact_or_stem(candidate, options) is None


def test_match_option_exact_or_stem_with_tier() -> None:
    assert match_option_exact_or_stem_with_tier("Alpha", ["Other", "alpha"]) == (1, "exact")
    assert match_option_exact_or_stem_with_tier("Years", ["Year", "Month"]) == (0, "stem")
    assert match_option_exact_or_stem_with_tier("County", ["County", "county"]) == (None, None)

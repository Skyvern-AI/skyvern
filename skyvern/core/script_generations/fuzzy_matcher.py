"""Fuzzy matching for form option labels.

Consolidates the duplicated option-matching logic used throughout the
form-filling pipeline into a single, configurable implementation.
"""

from __future__ import annotations

import re
from typing import Literal

import structlog

LOG = structlog.get_logger()

_WORD_RE = re.compile(r"\w+")


_NORMALIZE_RE = re.compile("['\u2018\u2019`]")


def _normalize(text: str) -> str:
    """Normalize text for matching: lowercase, strip apostrophes/quotes."""
    return _NORMALIZE_RE.sub("", text.lower().strip())


def _words(text: str) -> set[str]:
    # Unlike `_normalize`, this joins a word only at a straight apostrophe and splits it at a curly one, so a label with
    # a curly "Master's" still shares the word "master" with the value "Master Degree".
    return set(_WORD_RE.findall(re.sub(r"['`]", "", text.lower())))


def normalize_option_label(text: str) -> str:
    """Public form of this module's matching fold. External pre-filters that ask "which options did the
    exact/stem tier see as equal" (Task V3's duplicate-row collapse) must use THIS, not a re-derived
    fold — any drift silently desynchronizes them from the tiers they interrogate."""
    return _normalize(text)


def match_option(candidate: str, options: list[str], *, min_substring_len: int = 3) -> int | None:
    """Find the best matching option index for a candidate value.

    Uses a 4-pass strategy:
      1. Exact match (case-insensitive, apostrophe-normalized)
      2. Substring containment (candidate in option or option in candidate)
      3. Stem match (e.g., "bachelors" matches "bachelor's degree")
      4. Word overlap scoring (Jaccard-like, threshold >= 50%)

    Args:
        candidate: The value to match (e.g., "Bachelor of Science").
        options: List of option labels to match against.
        min_substring_len: Minimum length for substring matches to avoid
            false positives on very short strings.

    Returns:
        Index of the best matching option, or None if no match found.
    """
    if not candidate or not options:
        return None

    candidate_norm = _normalize(candidate)

    # Pass 1: exact match (normalized)
    for i, opt in enumerate(options):
        if _normalize(opt) == candidate_norm:
            return i

    # Pass 2: substring containment (normalized, both directions)
    best_sub_idx: int | None = None
    best_sub_len = 0
    for i, opt in enumerate(options):
        opt_norm = _normalize(opt)
        if len(candidate_norm) >= min_substring_len and candidate_norm in opt_norm:
            if len(candidate_norm) > best_sub_len:
                best_sub_len = len(candidate_norm)
                best_sub_idx = i
        elif len(opt_norm) >= min_substring_len and opt_norm in candidate_norm:
            if len(opt_norm) > best_sub_len:
                best_sub_len = len(opt_norm)
                best_sub_idx = i
    if best_sub_idx is not None:
        return best_sub_idx

    # Pass 3: stem match — strip trailing 's' and compare
    # Catches: "bachelors" ↔ "bachelor's", "masters" ↔ "master's"
    candidate_stem = candidate_norm.rstrip("s")
    if len(candidate_stem) >= min_substring_len:
        for i, opt in enumerate(options):
            opt_stem = _normalize(opt).rstrip("s")
            if len(opt_stem) < min_substring_len:
                continue
            if candidate_stem in opt_stem or opt_stem in candidate_stem:
                return i

    # Pass 4: word overlap scoring
    candidate_words = _words(candidate)
    if not candidate_words:
        return None

    best_overlap_idx: int | None = None
    best_overlap_score = 0.0
    for i, opt in enumerate(options):
        opt_words = _words(opt)
        if not opt_words:
            continue
        overlap = len(candidate_words & opt_words)
        score = overlap / max(len(candidate_words), len(opt_words))
        if score > best_overlap_score:
            best_overlap_score = score
            best_overlap_idx = i

    if best_overlap_score >= 0.5 and best_overlap_idx is not None:
        return best_overlap_idx

    return None


def match_option_exact_or_stem_with_tier(
    candidate: str,
    options: list[str],
    *,
    min_stem_len: int = 3,
) -> tuple[int | None, Literal["exact", "stem"] | None]:
    """Find an exact or singular/plural stem option match and its tier.

    This deliberately excludes substring and word-overlap matches. A
    ``(None, None)`` result is the safe fallback signal for the LLM path.
    """
    if not candidate or not options:
        return None, None

    candidate_norm = _normalize(candidate)
    exact_matches = [i for i, opt in enumerate(options) if _normalize(opt) == candidate_norm]
    if len(exact_matches) == 1:
        return exact_matches[0], "exact"
    if len(exact_matches) > 1:
        return None, None

    # Simple trailing-s stripping is intentionally precision-first; min_stem_len keeps non-linguistic stems safe.
    candidate_stem = candidate_norm.rstrip("s")
    if len(candidate_stem) < min_stem_len:
        return None, None

    stem_matches = [
        i
        for i, opt in enumerate(options)
        if len(opt_stem := _normalize(opt).rstrip("s")) >= min_stem_len and opt_stem == candidate_stem
    ]
    if len(stem_matches) == 1:
        return stem_matches[0], "stem"

    return None, None


def match_option_exact_or_stem(candidate: str, options: list[str], *, min_stem_len: int = 3) -> int | None:
    """Find an exact or singular/plural stem option match."""
    return match_option_exact_or_stem_with_tier(candidate, options, min_stem_len=min_stem_len)[0]

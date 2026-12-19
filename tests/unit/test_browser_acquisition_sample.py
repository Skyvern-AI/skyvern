from __future__ import annotations

import pytest

from skyvern.webeye import browser_acquisition_sample as sample_mod
from skyvern.webeye.browser_acquisition_sample import (
    FALLBACK_TARGET_LOCAL,
    acquire_first_try_fields,
    begin_browser_acquisition_sample,
    browser_acquisition_scope,
    close_browser_acquisition_sample,
    current_browser_acquisition_sample,
    note_effective_family,
    note_failure_stage,
    note_fallback_target,
    note_provider_create_attempts,
)


@pytest.fixture(autouse=True)
def _clean_scope() -> None:
    token = sample_mod._current_sample.set(None)
    try:
        yield
    finally:
        sample_mod._current_sample.reset(token)


# --------------------------- predicate --------------------------------------------------------


# --------------------------- enrichment payload -----------------------------------------------


def test_enrichment_empty_without_scope() -> None:
    assert acquire_first_try_fields(outcome_success=True) == {}


# --------------------------- recorders / scope ------------------------------------------------


def test_fallback_clears_stale_failure_stage() -> None:
    # F5: a stage classification recorded before the degrade must not attribute a later
    # fallback-path failure to the abandoned stage.
    token = begin_browser_acquisition_sample()
    note_failure_stage("provider_create_attempt_timeout")
    note_fallback_target(FALLBACK_TARGET_LOCAL)
    sample = current_browser_acquisition_sample()
    assert sample is not None
    assert sample.failure_stage is None
    assert sample.fallback_target == FALLBACK_TARGET_LOCAL
    close_browser_acquisition_sample(token)


def test_fallback_preserves_provider_count() -> None:
    token = begin_browser_acquisition_sample(requested_family="browser-use")
    note_provider_create_attempts(2)  # vendor retried then failed
    note_fallback_target(FALLBACK_TARGET_LOCAL)
    note_effective_family("stealth-chromium")
    fields = acquire_first_try_fields(outcome_success=True)
    close_browser_acquisition_sample(token)
    assert fields["provider_create_retry_count"] == 1
    assert fields["fallback_target"] == FALLBACK_TARGET_LOCAL
    assert fields["first_try_success"] is False
    assert fields["effective_browser_family"] == "stealth-chromium"


def test_scope_opens_for_create_and_attach_but_not_reuse() -> None:
    # create and attach both open a scope (the final mode is not known until dispatch — a vendor
    # branch may create despite a fallback address); only an explicit reuse opens nothing. Inclusion
    # for a true attach is enforced at emit time by the resolved acquire_mode, not by the scope.
    for mode in ("create", "attach"):
        with browser_acquisition_scope(mode):
            assert current_browser_acquisition_sample() is not None
        assert current_browser_acquisition_sample() is None
    with browser_acquisition_scope("reuse"):
        assert current_browser_acquisition_sample() is None

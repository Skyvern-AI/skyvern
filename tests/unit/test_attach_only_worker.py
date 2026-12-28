"""An attach-only worker must refuse a browser it would have to launch, at startup.

The worker this guards carries no browser binary at all -- that is what lets its image be arm64,
since the browsers a worker launches are x86_64-only on Linux. Configured with a launching browser type it
would not fail at boot but somewhere inside the first run, as an unclassified crash on a code path
that should have been unreachable.
"""

from __future__ import annotations

import pytest

from skyvern.webeye.attach_only import (
    LaunchingBrowserInAttachOnlyWorker,
    assert_attach_only_capable,
    is_attach_only_browser_type,
)


@pytest.mark.parametrize(
    "browser_type",
    ["chromium-headless", "chromium-headful", "stealth-chromium", "chrome-persistent-stealth"],  # oss-sync: allow
)
def test_a_launching_source_is_refused_at_startup(browser_type: str) -> None:
    assert is_attach_only_browser_type(browser_type) is False
    with pytest.raises(LaunchingBrowserInAttachOnlyWorker) as excinfo:
        assert_attach_only_capable(browser_type)
    # The message must say what to do, not merely that something is wrong.
    assert browser_type in str(excinfo.value)
    assert "cdp-connect" in str(excinfo.value)


def test_an_unknown_source_is_refused_rather_than_assumed_safe() -> None:
    with pytest.raises(LaunchingBrowserInAttachOnlyWorker):
        assert_attach_only_capable("some-new-browser-type")


class TestEnforcement:
    """With enforcement on, a path that should be unreachable must fail the run, not degrade.

    A stub that returns something plausible is the expensive failure: the run continues, produces a
    wrong result, and nothing in the logs says why. A named exception shows up in a canary as a
    failed run with a cause attached.
    """

    def setup_method(self) -> None:
        from skyvern.webeye.attach_only import enforce_attach_only

        enforce_attach_only(True)

    def teardown_method(self) -> None:
        from skyvern.webeye.attach_only import enforce_attach_only

        enforce_attach_only(False)

    def test_page_video_fails_the_run_instead_of_reporting_none(self) -> None:
        from skyvern.webeye.attach_only import AttachOnlyViolation
        from skyvern.webeye.skycdp.facade.page import Page

        page = Page.__new__(Page)
        with pytest.raises(AttachOnlyViolation):
            _ = page.video


class TestEnforcementOffByDefault:
    """The same code serves the browser-carrying fleet, which must be completely unaffected."""

    def test_page_video_reports_none_when_not_enforcing(self) -> None:
        from skyvern.webeye.attach_only import is_enforcing
        from skyvern.webeye.skycdp.facade.page import Page

        assert is_enforcing() is False
        assert Page.__new__(Page).video is None

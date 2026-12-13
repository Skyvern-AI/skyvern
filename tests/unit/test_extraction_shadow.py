"""Unit tests for the extract-information shadow-mode correctness verification."""

from __future__ import annotations

from typing import Any

import pytest

from skyvern.forge.sdk.cache import extraction_shadow

# ---------------------------------------------------------------------------
# compare_results — strict equality
# ---------------------------------------------------------------------------


def test_compare_strict_field_value_mismatch_reports_diff() -> None:
    cached = {"title": "Invoice #123", "total": 42.5}
    fresh = {"title": "Invoice #123", "total": 42.6}
    result = extraction_shadow.compare_results(cached, fresh, schema=None)
    assert result.match is False
    assert result.mode == "strict"
    # diff_summary should name the mismatching path.
    assert "total" in result.diff_summary
    # And must NOT leak the raw mismatching values — we care about which path
    # differed, not the exact content (diff_summary is going to a log line).
    assert "42.5" not in str(result.diff_summary)
    assert "42.6" not in str(result.diff_summary)


# ---------------------------------------------------------------------------
# compare_results — semantic list-as-set when schema declares uniqueItems
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# compare_results — combinator schemas (allOf/anyOf/oneOf)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# compare_results — $ref resolution for Pydantic-generated schemas
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# compare_results — bool vs int must be a mismatch (Python treats True == 1)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# compare_results — uniqueItems set comparison must preserve multiplicity
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# compare_results — uniqueItems inside array items (nested arrays)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Test helpers
# ---------------------------------------------------------------------------


class _DummyLogCapture:
    """Structlog capture helper — records each call as (event, kwargs)."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def debug(self, event: str, **kwargs: Any) -> None:
        self.calls.append((event, kwargs))

    def info(self, event: str, **kwargs: Any) -> None:
        self.calls.append((event, kwargs))

    def warning(self, event: str, **kwargs: Any) -> None:
        self.calls.append((event, kwargs))


# ---------------------------------------------------------------------------
# run_shadow_comparison — exception sanitization
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_run_shadow_comparison_error_log_does_not_leak_exception_message() -> None:
    """Exception messages can contain raw LLM response payloads — log only the type."""
    captured = _DummyLogCapture()

    async def llm_call() -> Any:
        raise ValueError("SSN: 123-45-6789 leaked from model response")

    await extraction_shadow.run_shadow_comparison(
        cache_key="k1",
        workflow_run_id="wfr_1",
        cached_value={"a": 1},
        cached_age_seconds=0.0,
        llm_call=llm_call,
        schema=None,
        logger=captured,
    )

    assert len(captured.calls) == 1
    _event, fields = captured.calls[0]
    flat = " ".join(str(v) for v in fields.values())
    assert "123-45-6789" not in flat
    assert "SSN" not in flat
    # Class name is fine to log.
    assert "ValueError" in flat


# ---------------------------------------------------------------------------
# run_shadow_comparison — background runner
# ---------------------------------------------------------------------------


async def _fresh_ok(_result: Any) -> Any:
    return _result

    # Default path should succeed without raising even when no logger override is provided.
    # We don't assert on caplog content (structlog routing varies by test env), only that
    # no exception escaped.


@pytest.mark.asyncio
async def test_schedule_shadow_check_skips_when_gate_returns_false() -> None:
    captured = _DummyLogCapture()

    async def gate() -> bool:
        return False

    async def llm_call() -> Any:  # pragma: no cover — must not be called
        raise AssertionError("LLM should not be called when gate is False")

    task = extraction_shadow.schedule_shadow_check(
        gate=gate,
        cache_key="k1",
        workflow_run_id="wfr_1",
        cached_value={"a": 1},
        cached_age_seconds=0.0,
        llm_call=llm_call,
        schema=None,
        logger=captured,
    )
    await task
    # One info log confirming the gate evaluated to False — used as the
    # sampling-rate denominator (status:skipped) alongside status:ok/error.
    assert len(captured.calls) == 1
    event, fields = captured.calls[0]
    assert event == "extract_information.shadow_comparison"
    assert fields["status"] == "skipped"

"""An employee's budget for a month: which runs count, and when it's used up."""

from __future__ import annotations

from datetime import datetime
from typing import NamedTuple
from zoneinfo import ZoneInfo

from skyvern.forge.sdk.db.datetime_utils import to_naive_utc


class Month(NamedTuple):
    name: str
    # UTC without a zone, like the columns.
    start: datetime
    next_start: datetime


def this_month(time_zone: str) -> Month:
    """The month that it is now where the employee lives. It starts at 0:00 there."""
    zone = ZoneInfo(time_zone)
    today = datetime.now(zone)
    start = datetime(today.year, today.month, 1, tzinfo=zone)
    next_start = datetime(today.year + today.month // 12, today.month % 12 + 1, 1, tzinfo=zone)
    return Month(f"{start:%B}", to_naive_utc(start), to_naive_utc(next_start))


def is_used_up(credits_used: int, monthly_budget_credits: int) -> bool:
    return credits_used >= monthly_budget_credits


def next_budget_at(monthly_budget_credits: int, month: Month) -> datetime | None:
    """None with a budget of $0, because no new month helps then."""
    return month.next_start if monthly_budget_credits > 0 else None

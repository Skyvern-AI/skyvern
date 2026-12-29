import base64
import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from skyvern.forge.sdk.integrations.google import calendar


def event_link(calendar_id: str, page: str = "event?eid=") -> str:
    eid = base64.urlsafe_b64encode(f"evt {calendar_id}".encode()).decode().rstrip("=")
    return f"https://calendar.google.com/calendar/u/0/r/{page}{eid}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("event", "calendar_id", "conflicts"),
    [
        ("evt", "primary", 0),
        ("evt", "primary", 1),
        (event_link("someone@example.com"), "someone@example.com", 0),
        (event_link("someone@m"), "someone@gmail.com", 0),
        (event_link("team@g"), "team@group.calendar.google.com", 0),
        (event_link("en.usa#holiday@v"), "en.usa#holiday@group.v.calendar.google.com", 0),
        (event_link("someone@m", "eventedit/"), "someone@gmail.com", 0),
    ],
    ids=[
        "first-write",
        "write-after-a-concurrent-add",
        "custom-domain-link",
        "gmail-link",
        "group-calendar-link",
        "holiday-calendar-link",
        "address-bar-link",
    ],
)
async def test_add_guests_keeps_the_events_other_guests(
    mock_sheets_transport: Callable[[Callable[[httpx.Request], httpx.Response]], None],
    event: str,
    calendar_id: str,
    conflicts: int,
) -> None:
    """Add guests drops the event's other guests, or misses the event its link names."""
    guests = [{"email": "first@example.com"}, {"email": "second@example.com"}]
    state: dict[str, Any] = {"etag": '"1"', "conflicts": conflicts}
    writes: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path != f"/calendar/v3/calendars/{calendar_id}/events/evt":
            return httpx.Response(404, json={"error": {"errors": [{"reason": "notFound"}], "message": "x"}})
        if request.method == "GET":
            return httpx.Response(200, json={"id": "evt", "etag": state["etag"], "attendees": list(guests)})
        writes.append({"if_match": request.headers.get("If-Match"), **json.loads(request.content)})
        if state["conflicts"]:
            state["conflicts"] -= 1
            # Someone else's sign-in lands between this run's read and its write.
            guests.append({"email": "concurrent@example.com"})
            state["etag"] = '"2"'
            return httpx.Response(412, json={"error": {"errors": [{"reason": "conditionNotMet"}], "message": "x"}})
        return httpx.Response(200, json={"id": "evt", "attendees": json.loads(request.content)["attendees"]})

    mock_sheets_transport(handler)

    output = await calendar.CALLS["add_guests"](
        "token", {"event_id": event, "emails": ["new@example.com", "First@example.com"]}, "o_test", "wr_test"
    )

    expected = [guest["email"] for guest in guests] + ["new@example.com"]
    assert len(writes) == conflicts + 1
    assert [guest["email"] for guest in writes[-1]["attendees"]] == expected
    assert writes[-1]["if_match"] == state["etag"]
    assert output["added"] == ["new@example.com"]
    assert [guest["email"] for guest in output["attendees"]] == expected

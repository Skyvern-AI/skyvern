import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from skyvern.forge.sdk.integrations.google import calendar


@pytest.mark.asyncio
@pytest.mark.parametrize("conflicts", [0, 1], ids=["first-write", "write-after-a-concurrent-add"])
async def test_add_guests_keeps_the_events_other_guests(
    mock_sheets_transport: Callable[[Callable[[httpx.Request], httpx.Response]], None], conflicts: int
) -> None:
    """Add guests drops the event's other guests."""
    guests = [{"email": "first@example.com"}, {"email": "second@example.com"}]
    state: dict[str, Any] = {"etag": '"1"', "conflicts": conflicts}
    writes: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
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
        "token", {"event_id": "evt", "emails": ["new@example.com", "First@example.com"]}, "o_test", "wr_test"
    )

    expected = [guest["email"] for guest in guests] + ["new@example.com"]
    assert len(writes) == conflicts + 1
    assert [guest["email"] for guest in writes[-1]["attendees"]] == expected
    assert writes[-1]["if_match"] == state["etag"]
    assert output["added"] == ["new@example.com"]
    assert [guest["email"] for guest in output["attendees"]] == expected

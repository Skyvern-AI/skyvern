import base64
import binascii
import datetime
import re
from collections.abc import Awaitable, Callable, Mapping
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

import httpx

from skyvern.forge.sdk.integrations.google.client import GoogleAPIError, error_from_response, request

CALENDAR_API_BASE = "https://www.googleapis.com/calendar/v3"
SEND_UPDATES_CHOICES = ("all", "externalOnly", "none")
ADD_GUESTS_MAX_TRIES = 3
MAX_CALENDAR_OPTIONS = 250
_DATE_ONLY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_HAS_OFFSET = re.compile(r"(Z|[+-]\d{2}:?\d{2})$", re.IGNORECASE)

ActionCall = Callable[[str, Mapping[str, Any], str, str], Awaitable[dict[str, Any]]]
OptionsCall = Callable[[str, str | None], Awaitable[tuple[list[dict[str, str]], bool]]]


class GoogleCalendarAPIError(GoogleAPIError):
    pass


ERROR_MESSAGES: dict[str, str] = {
    "forbiddenForNonOrganizer": "Only the event's organizer can change its guests.",
    "conditionNotMet": "The event kept changing while guests were being added. Run again.",
}


def _text(inputs: Mapping[str, Any], name: str) -> str:
    value = inputs.get(name)
    return value.strip() if isinstance(value, str) else ""


def _texts(inputs: Mapping[str, Any], name: str) -> list[str]:
    value = inputs.get(name)
    items = value if isinstance(value, list) else []
    unique: dict[str, str] = {}
    for item in items:
        if isinstance(item, str) and item.strip():
            unique.setdefault(item.strip().lower(), item.strip())
    return list(unique.values())


def calendar_reference(value: str) -> str:
    """``primary``, a calendar ID, or a Google Calendar link carrying ``src=``."""
    value = value.strip()
    if not value:
        return "primary"
    if value.startswith(("http://", "https://")):
        found = parse_qs(urlparse(value).query).get("src")
        if not found or not found[0].strip():
            raise ValueError("Google Calendar: this calendar link has no calendar in it. Paste the calendar's ID.")
        return found[0].strip()
    return value


def event_reference(value: str) -> tuple[str, str | None]:
    """An event ID, or a Google Calendar event link whose ``eid`` decodes to "<event id> <calendar>"."""
    value = value.strip()
    if not value.startswith(("http://", "https://")):
        return value, None
    eid = (parse_qs(urlparse(value).query).get("eid") or [""])[0].strip()
    try:
        decoded = base64.urlsafe_b64decode(eid + "=" * (-len(eid) % 4)).decode()
    except (binascii.Error, UnicodeDecodeError):
        decoded = ""
    event_id, _, calendar_id = decoded.partition(" ")
    if not event_id:
        raise ValueError("Google Calendar: this event link has no event in it. Paste the event's ID.")
    return event_id, calendar_id.strip() or None


def _event_url(inputs: Mapping[str, Any]) -> str:
    event_id, link_calendar = event_reference(_text(inputs, "event_id"))
    calendar_id = calendar_reference(_text(inputs, "calendar_id"))
    if link_calendar and calendar_id == "primary":
        calendar_id = link_calendar
    return _events_url(calendar_id, event_id)


def _timestamp(inputs: Mapping[str, Any], name: str) -> str:
    value = _text(inputs, name)
    if not value:
        return ""
    try:
        datetime.datetime.fromisoformat(value)
    except ValueError:
        value = ""
    if _DATE_ONLY.match(value) or not _HAS_OFFSET.search(value):
        raise ValueError(
            f"Google Calendar: '{name}' must be a date and time with an offset, such as 2026-01-15T09:00:00Z."
        )
    return value


def _max_results(inputs: Mapping[str, Any]) -> int:
    value = inputs.get("max_results")
    if value is None or value == "":
        return 25
    try:
        return max(1, min(int(value), 250))
    except (TypeError, ValueError):
        raise ValueError("Google Calendar: 'max_results' must be a whole number.") from None


def _events_url(calendar_id: str, event_id: str | None = None) -> str:
    url = f"{CALENDAR_API_BASE}/calendars/{quote(calendar_id, safe='')}/events"
    return f"{url}/{quote(event_id, safe='')}" if event_id else url


def _send_updates(inputs: Mapping[str, Any], default: str) -> str:
    value = _text(inputs, "send_updates") or default
    if value not in SEND_UPDATES_CHOICES:
        raise ValueError(f"Google Calendar: 'send_updates' must be one of {', '.join(SEND_UPDATES_CHOICES)}.")
    return value


def _raise_for_error(response: httpx.Response) -> None:
    if response.is_success:
        return
    raise error_from_response(
        response,
        GoogleCalendarAPIError,
        default_message="Google Calendar API error",
        body_text_when_message_missing=False,
    )


async def _call(method: str, url: str, access_token: str, **kwargs: Any) -> dict[str, Any]:
    response = await request(method, url, access_token=access_token, error_class=GoogleCalendarAPIError, **kwargs)
    _raise_for_error(response)
    if not response.content:
        return {}
    try:
        return response.json()
    except ValueError:
        raise GoogleCalendarAPIError(
            status=response.status_code, code="invalidResponse", message="Google Calendar sent a reply that is not JSON"
        ) from None


def event_output(event: Mapping[str, Any]) -> dict[str, Any]:
    start = event.get("start") or {}
    end = event.get("end") or {}
    return {
        "id": event.get("id"),
        "summary": event.get("summary"),
        "description": event.get("description"),
        "location": event.get("location"),
        "start": start.get("dateTime") or start.get("date"),
        "end": end.get("dateTime") or end.get("date"),
        "html_link": event.get("htmlLink"),
        "status": event.get("status"),
        "organizer_email": (event.get("organizer") or {}).get("email"),
        "attendees": [
            {"email": attendee.get("email"), "response_status": attendee.get("responseStatus")}
            for attendee in event.get("attendees") or []
        ],
        "meet_link": event.get("hangoutLink"),
    }


def _event_times(inputs: Mapping[str, Any]) -> tuple[dict[str, str], dict[str, str]]:
    start, end, time_zone = _text(inputs, "start"), _text(inputs, "end"), _text(inputs, "time_zone")
    if _DATE_ONLY.match(start):
        try:
            start_date = datetime.date.fromisoformat(start)
            if not end:
                # Google's end date is exclusive, so a one-day event ends the next day.
                end = (start_date + datetime.timedelta(days=1)).isoformat()
        except (ValueError, OverflowError):
            raise ValueError("Google Calendar: 'start' is not a real date (YYYY-MM-DD).") from None
        if not _DATE_ONLY.match(end):
            raise ValueError("Google Calendar: 'end' must be a date (YYYY-MM-DD) when 'start' is a date.")
        return {"date": start}, {"date": end}
    if not end:
        raise ValueError("Google Calendar: 'end' is required when 'start' has a time.")
    times = []
    for name, value in (("start", start), ("end", end)):
        try:
            if _DATE_ONLY.match(value):
                raise ValueError
            datetime.datetime.fromisoformat(value)
        except ValueError:
            raise ValueError(
                f"Google Calendar: '{name}' must be a date (YYYY-MM-DD) or a date and time "
                "(YYYY-MM-DDTHH:MM:SS, with an offset or a time zone)."
            ) from None
        if not _HAS_OFFSET.search(value) and not time_zone:
            raise ValueError(f"Google Calendar: '{name}' has no offset, so 'time_zone' is required.")
        times.append({"dateTime": value, **({"timeZone": time_zone} if time_zone else {})})
    return times[0], times[1]


async def find_events(
    access_token: str, inputs: Mapping[str, Any], organization_id: str, workflow_run_id: str
) -> dict[str, Any]:
    time_min = _timestamp(inputs, "time_min") or datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds")
    params: dict[str, Any] = {
        "singleEvents": "true",
        "orderBy": "startTime",
        "timeMin": time_min,
        "maxResults": _max_results(inputs),
    }
    if query := _text(inputs, "query"):
        params["q"] = query
    if time_max := _timestamp(inputs, "time_max"):
        params["timeMax"] = time_max
    found = await _call(
        "GET", _events_url(calendar_reference(_text(inputs, "calendar_id"))), access_token, params=params
    )
    events = [event_output(event) for event in found.get("items") or []]
    return {"events": events, "count": len(events), "has_more": bool(found.get("nextPageToken"))}


async def get_event(
    access_token: str, inputs: Mapping[str, Any], organization_id: str, workflow_run_id: str
) -> dict[str, Any]:
    return event_output(await _call("GET", _event_url(inputs), access_token))


async def create_event(
    access_token: str, inputs: Mapping[str, Any], organization_id: str, workflow_run_id: str
) -> dict[str, Any]:
    start, end = _event_times(inputs)
    body: dict[str, Any] = {"summary": _text(inputs, "summary"), "start": start, "end": end}
    for name in ("description", "location"):
        if value := _text(inputs, name):
            body[name] = value
    if attendees := _texts(inputs, "attendees"):
        body["attendees"] = [{"email": email} for email in attendees]
    # Sent once: Google may have created the event even when its reply was lost.
    created = await _call(
        "POST",
        _events_url(calendar_reference(_text(inputs, "calendar_id"))),
        access_token,
        params={"sendUpdates": _send_updates(inputs, "none")},
        json=body,
        max_attempts=1,
    )
    return event_output(created)


async def add_guests(
    access_token: str, inputs: Mapping[str, Any], organization_id: str, workflow_run_id: str
) -> dict[str, Any]:
    """Write the event's whole guest list back with the new addresses, guarded by its etag against a concurrent add."""
    url = _event_url(inputs)
    wanted = _texts(inputs, "emails")
    if not wanted:
        raise ValueError("Google Calendar: 'emails' needs at least one email address.")
    send_updates = _send_updates(inputs, "all")
    for attempt in range(1, ADD_GUESTS_MAX_TRIES + 1):
        event = await _call("GET", url, access_token)
        guests = list(event.get("attendees") or [])
        known = {str(guest.get("email", "")).lower() for guest in guests}
        added = [email for email in wanted if email.lower() not in known]
        if not added:
            return {**event_output(event), "added": []}
        try:
            updated = await _call(
                "PATCH",
                url,
                access_token,
                params={"sendUpdates": send_updates},
                json={"attendees": [*guests, *({"email": email} for email in added)]},
                headers={"If-Match": str(event["etag"])} if event.get("etag") else None,
                max_attempts=1,
            )
        except GoogleCalendarAPIError as error:
            # 412 means Google applied nothing, so reading again and resending cannot double a write.
            if error.status == 412 and attempt < ADD_GUESTS_MAX_TRIES:
                continue
            raise
        return {**event_output(updated), "added": added}
    raise AssertionError("unreachable")


async def calendar_options(access_token: str, parent: str | None) -> tuple[list[dict[str, str]], bool]:
    found = await _call(
        "GET",
        f"{CALENDAR_API_BASE}/users/me/calendarList",
        access_token,
        params={"maxResults": MAX_CALENDAR_OPTIONS},
        max_attempts=1,
    )
    items = sorted(found.get("items") or [], key=lambda item: not item.get("primary"))
    options = [
        {"value": str(item["id"]), "label": str(item.get("summaryOverride") or item.get("summary") or item["id"])}
        for item in items
        if item.get("id")
    ]
    return options, bool(found.get("nextPageToken"))


CALLS: dict[str, ActionCall] = {
    "find_events": find_events,
    "get_event": get_event,
    "create_event": create_event,
    "add_guests": add_guests,
}
OPTIONS: dict[str, OptionsCall] = {"calendars": calendar_options}

import base64
import binascii
import datetime
import re
from collections.abc import Awaitable, Callable, Mapping
from typing import Any
from urllib.parse import parse_qs, quote, urlparse

import httpx

from skyvern.forge.sdk.integrations.action_inputs import text_input
from skyvern.forge.sdk.integrations.google.client import GoogleAPIError, error_from_response, request
from skyvern.forge.sdk.integrations.google.mcp import GoogleMCPClient, MCPAction

CALENDAR_API_BASE = "https://www.googleapis.com/calendar/v3"
SEND_UPDATES_CHOICES = ("all", "externalOnly", "none")
ADD_GUESTS_MAX_TRIES = 3
MAX_CALENDAR_OPTIONS = 250
# An event link shortens these calendar domains to one letter.
_LINK_CALENDAR_DOMAINS = {
    "m": "gmail.com",
    "g": "group.calendar.google.com",
    "h": "holiday.calendar.google.com",
    "i": "import.calendar.google.com",
    "v": "group.v.calendar.google.com",
}
_DATE_ONLY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_HAS_OFFSET = re.compile(r"(Z|[+-]\d{2}:?\d{2})$", re.IGNORECASE)

ActionCall = Callable[[str, Mapping[str, Any], str, str], Awaitable[dict[str, Any]]]
OptionsCall = Callable[[str, str | None], Awaitable[tuple[list[dict[str, str]], bool]]]


class GoogleCalendarAPIError(GoogleAPIError):
    pass


ERROR_MESSAGES: dict[str, str] = {
    "forbiddenForNonOrganizer": "Only the event's organizer can change its guests.",
    "conditionNotMet": "The event kept changing while guests were being added. Run again.",
    "timeRangeEmpty": (
        "The end must be later than the start. Find events starts at 'Ends after', or now if that is empty, "
        "and ends at 'Starts before'."
    ),
}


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
    """An event ID, or a Google Calendar event link whose ``eid``, in its query or after ``/eventedit/``, decodes to
    "<event id> <calendar>"."""
    value = value.strip()
    if not value.startswith(("http://", "https://")):
        return value, None
    link = urlparse(value)
    in_path = link.path.partition("/eventedit/")[2].partition("/")[0]
    eid = (parse_qs(link.query).get("eid") or [in_path])[0].strip()
    try:
        decoded = base64.urlsafe_b64decode(eid + "=" * (-len(eid) % 4)).decode()
    except (binascii.Error, UnicodeDecodeError):
        decoded = ""
    event_id, _, calendar_id = decoded.partition(" ")
    if not event_id:
        raise ValueError("Google Calendar: this event link has no event in it. Paste the event's ID.")
    name, _, domain = calendar_id.strip().rpartition("@")
    return event_id, f"{name}@{_LINK_CALENDAR_DOMAINS.get(domain, domain)}" if name else domain or None


def _event_address(inputs: Mapping[str, Any]) -> tuple[str, str]:
    event_id, link_calendar = event_reference(text_input(inputs, "event_id"))
    calendar_id = calendar_reference(text_input(inputs, "calendar_id"))
    if link_calendar and calendar_id == "primary":
        calendar_id = link_calendar
    return calendar_id, event_id


def _event_url(inputs: Mapping[str, Any]) -> str:
    return _events_url(*_event_address(inputs))


def _timestamp(inputs: Mapping[str, Any], name: str) -> str:
    value = text_input(inputs, name)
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
    value = text_input(inputs, "send_updates") or default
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
    start, end, time_zone = text_input(inputs, "start"), text_input(inputs, "end"), text_input(inputs, "time_zone")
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
    if query := text_input(inputs, "query"):
        params["q"] = query
    if time_max := _timestamp(inputs, "time_max"):
        params["timeMax"] = time_max
    found = await _call(
        "GET", _events_url(calendar_reference(text_input(inputs, "calendar_id"))), access_token, params=params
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
    body: dict[str, Any] = {"summary": text_input(inputs, "summary"), "start": start, "end": end}
    for name in ("description", "location"):
        if value := text_input(inputs, name):
            body[name] = value
    if attendees := _texts(inputs, "attendees"):
        body["attendees"] = [{"email": email} for email in attendees]
    # Sent once: Google may have created the event even when its reply was lost.
    created = await _call(
        "POST",
        _events_url(calendar_reference(text_input(inputs, "calendar_id"))),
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


async def _calendar_list(access_token: str, **filters: str) -> tuple[list[dict[str, str]], bool]:
    found = await _call(
        "GET",
        f"{CALENDAR_API_BASE}/users/me/calendarList",
        access_token,
        params={"maxResults": MAX_CALENDAR_OPTIONS, **filters},
        max_attempts=1,
    )
    items = sorted(found.get("items") or [], key=lambda item: not item.get("primary"))
    options = [
        {"value": str(item["id"]), "label": str(item.get("summaryOverride") or item.get("summary") or item["id"])}
        for item in items
        if item.get("id")
    ]
    return options, bool(found.get("nextPageToken"))


async def calendar_options(access_token: str, parent: str | None) -> tuple[list[dict[str, str]], bool]:
    return await _calendar_list(access_token)


async def writable_calendar_options(access_token: str, parent: str | None) -> tuple[list[dict[str, str]], bool]:
    return await _calendar_list(access_token, minAccessRole="writer")


CALLS: dict[str, ActionCall] = {
    "find_events": find_events,
    "get_event": get_event,
    "create_event": create_event,
    "add_guests": add_guests,
}
OPTIONS: dict[str, OptionsCall] = {"calendars": calendar_options, "writable_calendars": writable_calendar_options}


_MCP_NOTIFICATION_LEVELS = {"all": "ALL", "externalOnly": "EXTERNAL_ONLY", "none": "NONE"}
# Google leaves the last two out unless they are named.
_MCP_EVENT_TYPES = ("DEFAULT", "OUT_OF_OFFICE", "FOCUS_TIME", "FROM_GMAIL", "WORKING_LOCATION", "BIRTHDAY")
# Without an end Google looks only seven days ahead.
_MCP_NO_END = "2100-01-01T00:00:00Z"


def _mcp_event_output(event: Mapping[str, Any]) -> dict[str, Any]:
    video = (event.get("conferenceData") or {}).get("videoEntryPoint") or {}
    link = str(video.get("uri") or "")
    # nosemgrep: incomplete-url-substring-sanitization
    is_meet = link.startswith("https://meet.google.com/")
    return event_output({**event, "hangoutLink": link if is_meet else None})


async def mcp_find_events(google: GoogleMCPClient, inputs: Mapping[str, Any]) -> dict[str, Any]:
    now = datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds")
    arguments: dict[str, Any] = {
        "calendarId": calendar_reference(text_input(inputs, "calendar_id")),
        "startTime": _timestamp(inputs, "time_min") or now,
        "endTime": _timestamp(inputs, "time_max") or _MCP_NO_END,
        "eventType": list(_MCP_EVENT_TYPES),
        "orderBy": "startTime",
        "pageSize": _max_results(inputs),
    }
    if query := text_input(inputs, "query"):
        arguments["fullText"] = query
    found = await google.read("calendar", "list_events", arguments)
    events = [_mcp_event_output(event) for event in found.get("events") or []]
    return {"events": events, "count": len(events), "has_more": bool(found.get("nextPageToken"))}


async def mcp_get_event(google: GoogleMCPClient, inputs: Mapping[str, Any]) -> dict[str, Any]:
    calendar_id, event_id = _event_address(inputs)
    return _mcp_event_output(
        await google.read("calendar", "get_event", {"calendarId": calendar_id, "eventId": event_id})
    )


async def mcp_create_event(google: GoogleMCPClient, inputs: Mapping[str, Any]) -> dict[str, Any]:
    start, end = _event_times(inputs)
    all_day = "date" in start
    arguments: dict[str, Any] = {
        "calendarId": calendar_reference(text_input(inputs, "calendar_id")),
        "summary": text_input(inputs, "summary"),
        "startTime": f"{start['date']}T00:00:00" if all_day else start["dateTime"],
        "endTime": f"{end['date']}T00:00:00" if all_day else end["dateTime"],
        "allDay": all_day,
        "notificationLevel": _MCP_NOTIFICATION_LEVELS[_send_updates(inputs, "none")],
    }
    time_zone = start.get("timeZone")
    # A time with an offset is exact, and Google wants no offset beside a time zone.
    if time_zone and not all(_HAS_OFFSET.search(moment["dateTime"]) for moment in (start, end)):
        arguments["timeZone"] = time_zone
    if attendees := _texts(inputs, "attendees"):
        arguments["attendees"] = [{"email": email} for email in attendees]
    for name in ("description", "location"):
        if value := text_input(inputs, name):
            arguments[name] = value
    return _mcp_event_output(await google.write("calendar", "create_event", arguments))


async def mcp_add_guests(google: GoogleMCPClient, inputs: Mapping[str, Any]) -> dict[str, Any]:
    calendar_id, event_id = _event_address(inputs)
    wanted = _texts(inputs, "emails")
    if not wanted:
        raise ValueError("Google Calendar: 'emails' needs at least one email address.")
    level = _MCP_NOTIFICATION_LEVELS[_send_updates(inputs, "all")]
    event_ids = {"calendarId": calendar_id, "eventId": event_id}
    event = await google.read("calendar", "get_event", event_ids)
    known = {str(guest.get("email", "")).lower() for guest in event.get("attendees") or []}
    added = [email for email in wanted if email.lower() not in known]
    if added:
        guests = [{"email": email} for email in added]
        event = await google.write(
            "calendar", "update_event", {**event_ids, "addedAttendees": guests, "notificationLevel": level}
        )
    return {**_mcp_event_output(event), "added": added}


async def mcp_calendar_options(google: GoogleMCPClient) -> tuple[list[dict[str, str]], bool]:
    """Google does not say here which calendars the account may change, so a list of those shows all of them."""
    found = await google.read("calendar", "list_calendars", {"pageSize": MAX_CALENDAR_OPTIONS})
    options = [
        {"value": str(item["id"]), "label": str(item.get("summary") or item["id"])}
        for item in found.get("calendars") or []
        if item.get("id")
    ]
    return options, bool(found.get("nextPageToken"))


MCP_ACTIONS: dict[str, MCPAction] = {
    "find_events": mcp_find_events,
    "get_event": mcp_get_event,
    "create_event": mcp_create_event,
    "add_guests": mcp_add_guests,
}
MCP_OPTIONS: dict[str, Callable[[GoogleMCPClient], Awaitable[tuple[list[dict[str, str]], bool]]]] = {
    "calendars": mcp_calendar_options,
    "writable_calendars": mcp_calendar_options,
}

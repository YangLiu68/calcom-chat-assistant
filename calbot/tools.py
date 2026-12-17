"""Tools the assistant can call, and how each one runs against cal.com.

Design notes
------------
* The model speaks local wall-clock time ("2026-12-17T15:00"); every UTC
  conversion happens here.
* Read-only tools run immediately. Tools that change the calendar
  (create / cancel / reschedule) are split in two: `prepare()` validates the
  request, checks availability and builds a human-readable preview, and
  `execute()` performs it after the user approves. A request that can't
  succeed (slot taken, booking already cancelled, …) fails in `prepare()`, so
  the user is never asked to confirm something that is bound to fail.
* Results for the model are compact JSON. Results meant for the user's eyes
  are returned separately as "cards" that the web UI / CLI render.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any
from collections.abc import Callable
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from . import timeutil as tu
from .calcom import CalAPIError, CalClient

log = logging.getLogger(__name__)

GATED_TOOLS = {"create_booking", "cancel_booking", "reschedule_booking"}

MAX_SLOT_WINDOW_DAYS = 21
MAX_LIST_WINDOW_DAYS = 62
MAX_BOOKINGS_RETURNED = 50

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


# ─────────────────────────────────────────────────────────────────────────────
# Tool schemas (what the model sees)
# ─────────────────────────────────────────────────────────────────────────────

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "list_bookings",
        "description": (
            "Look up the user's scheduled meetings (cal.com bookings) in a date range. Call this whenever the "
            "user asks what's on their calendar or about their availability, and before cancelling or "
            "rescheduling, to find the exact booking they mean (\"my 3pm\", \"the call with Sarah\"). Returns "
            "each booking's uid, title, local start/end, status, attendees and meeting link."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "start_date": {
                    "type": "string",
                    "description": "First local day to include, YYYY-MM-DD. Defaults to today "
                                   "(or 7 days ago for status=past).",
                },
                "end_date": {
                    "type": "string",
                    "description": "Last local day to include (inclusive), YYYY-MM-DD. Defaults to 6 days "
                                   "after start_date (today for status=past).",
                },
                "status": {
                    "type": "string",
                    "enum": ["active", "upcoming", "past", "cancelled", "unconfirmed"],
                    "description": "active (default): every non-cancelled booking in the range, including ones "
                                   "earlier today. upcoming: not yet ended. past: already ended. cancelled. "
                                   "unconfirmed: waiting for the user to accept.",
                },
                "attendee": {
                    "type": "string",
                    "description": "Optional filter: part of an attendee's name or email, or of the title.",
                },
                "show_to_user": {
                    "type": "boolean",
                    "description": "true when the user asked to see their schedule — the app renders the "
                                   "bookings as cards. false when you're only looking something up for yourself "
                                   "(e.g. finding the booking to move).",
                },
            },
            "required": ["show_to_user"],
            "additionalProperties": False,
        },
    },
    {
        "name": "get_booking",
        "description": "Get the full details of one booking by its uid (attendees, description, location, status).",
        "input_schema": {
            "type": "object",
            "properties": {"uid": {"type": "string", "description": "The booking uid."}},
            "required": ["uid"],
            "additionalProperties": False,
        },
    },
    {
        "name": "find_available_slots",
        "description": (
            "Find open times on the user's calendar for one of their event types. Call this before proposing "
            "or booking any time, and before rescheduling (pass reschedule_booking_uid). Returns available "
            "local start times per day; if the window is full it also returns the next day with openings."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "event_type_id": {"type": "integer", "description": "Id of the event type to book."},
                "start": {
                    "type": "string",
                    "description": "Window start: YYYY-MM-DD (from the start of that day) or "
                                   "YYYY-MM-DDTHH:MM local time.",
                },
                "end": {
                    "type": "string",
                    "description": "Window end: YYYY-MM-DD (through the end of that day) or "
                                   "YYYY-MM-DDTHH:MM local time. Max 21 days after start.",
                },
                "duration_minutes": {
                    "type": "integer",
                    "description": "Only for event types that offer several durations.",
                },
                "reschedule_booking_uid": {
                    "type": "string",
                    "description": "When rescheduling: the uid of the booking being moved, so its current "
                                   "time doesn't count as busy.",
                },
                "show_to_user": {
                    "type": "boolean",
                    "description": "true to show these open times to the user as clickable options (they "
                                   "asked when they're free, or you're offering a choice).",
                },
            },
            "required": ["event_type_id", "start", "end", "show_to_user"],
            "additionalProperties": False,
        },
    },
    {
        "name": "create_booking",
        "description": (
            "Book a new meeting: creates a cal.com booking of one of the user's event types with the given "
            "attendee, who is emailed an invite. Only use a start time returned by find_available_slots. The "
            "app shows the user a confirmation card and creates the booking only if they approve, so call "
            "this directly instead of asking for confirmation in text."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "event_type_id": {"type": "integer"},
                "start": {"type": "string", "description": "Local start time, YYYY-MM-DDTHH:MM."},
                "attendee_name": {"type": "string"},
                "attendee_email": {"type": "string"},
                "attendee_timezone": {
                    "type": "string",
                    "description": "IANA time zone of the attendee if known (e.g. Europe/London). "
                                   "Defaults to the user's time zone.",
                },
                "duration_minutes": {
                    "type": "integer",
                    "description": "Only for event types that offer several durations.",
                },
                "guests": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Additional guest emails.",
                },
                "notes": {
                    "type": "string",
                    "description": "Optional context shown in the invite, e.g. 'Intro call — Senior Engineer "
                                   "candidate'.",
                },
            },
            "required": ["event_type_id", "start", "attendee_name", "attendee_email"],
            "additionalProperties": False,
        },
    },
    {
        "name": "reschedule_booking",
        "description": (
            "Move an existing booking to a new start time (same event type and attendees; attendees get an "
            "updated invite). Check the new time with find_available_slots (with reschedule_booking_uid) "
            "first. The app asks the user to confirm before anything changes."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "uid": {"type": "string", "description": "uid of the booking to move."},
                "new_start": {"type": "string", "description": "New local start time, YYYY-MM-DDTHH:MM."},
                "reason": {"type": "string", "description": "Optional reason shared with attendees."},
            },
            "required": ["uid", "new_start"],
            "additionalProperties": False,
        },
    },
    {
        "name": "cancel_booking",
        "description": (
            "Cancel a booking; attendees are notified. Find the exact booking first (list_bookings). The app "
            "asks the user to confirm before it is cancelled."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "uid": {"type": "string", "description": "uid of the booking to cancel."},
                "reason": {"type": "string", "description": "Optional reason shared with attendees."},
            },
            "required": ["uid"],
            "additionalProperties": False,
        },
    },
    {
        "name": "list_event_types",
        "description": (
            "Refresh the list of the user's event types (the kinds of meetings that can be booked: id, title, "
            "duration). The session context already includes them; call this only if one seems missing or "
            "the user says they changed them."
        ),
        "input_schema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
]

TOOL_STATUS_LABELS = {
    "list_bookings": "Checking your calendar",
    "get_booking": "Pulling up the booking",
    "find_available_slots": "Looking for open times",
    "create_booking": "Preparing the booking",
    "reschedule_booking": "Preparing the reschedule",
    "cancel_booking": "Preparing the cancellation",
    "list_event_types": "Loading your event types",
}


# ─────────────────────────────────────────────────────────────────────────────
# Input models (we validate everything the model sends)
# ─────────────────────────────────────────────────────────────────────────────

class _In(BaseModel):
    model_config = ConfigDict(extra="ignore")


class ListBookingsIn(_In):
    start_date: str | None = None
    end_date: str | None = None
    status: str = "active"
    attendee: str | None = None
    show_to_user: bool = True


class GetBookingIn(_In):
    uid: str = Field(min_length=1)


class FindSlotsIn(_In):
    event_type_id: int
    start: str
    end: str
    duration_minutes: int | None = None
    reschedule_booking_uid: str | None = None
    show_to_user: bool = False


class CreateBookingIn(_In):
    event_type_id: int
    start: str
    attendee_name: str = Field(min_length=1)
    attendee_email: str = Field(min_length=3)
    attendee_timezone: str | None = None
    duration_minutes: int | None = None
    guests: list[str] = Field(default_factory=list)
    notes: str | None = None


class RescheduleIn(_In):
    uid: str = Field(min_length=1)
    new_start: str
    reason: str | None = None


class CancelIn(_In):
    uid: str = Field(min_length=1)
    reason: str | None = None


_INPUT_MODELS: dict[str, type[_In]] = {
    "list_bookings": ListBookingsIn,
    "get_booking": GetBookingIn,
    "find_available_slots": FindSlotsIn,
    "create_booking": CreateBookingIn,
    "reschedule_booking": RescheduleIn,
    "cancel_booking": CancelIn,
    "list_event_types": _In,
}


# ─────────────────────────────────────────────────────────────────────────────
# Results
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class ToolOutcome:
    """Result of running a tool: JSON for the model, plus an optional UI card."""

    content: str
    is_error: bool = False
    card: dict[str, Any] | None = None
    calendar_changed: bool = False

    @classmethod
    def ok(cls, data: Any, card: dict[str, Any] | None = None, calendar_changed: bool = False) -> ToolOutcome:
        return cls(content=_dump(data), card=card, calendar_changed=calendar_changed)

    @classmethod
    def error(cls, message: str, **extra: Any) -> ToolOutcome:
        return cls(content=_dump({"error": message, **extra}), is_error=True)


@dataclass
class PreparedAction:
    """A validated calendar change waiting for the user's approval."""

    tool: str
    tool_use_id: str
    verb: str                     # "Book" | "Reschedule" | "Cancel"
    title: str
    lines: list[str]
    payload: dict[str, Any]
    danger: bool = False
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])

    def to_view(self) -> dict[str, Any]:
        return {"id": self.id, "tool": self.tool, "verb": self.verb, "title": self.title,
                "lines": self.lines, "danger": self.danger}

    def summary(self) -> str:
        return f"{self.verb}: {self.title} — " + "; ".join(self.lines)


def _dump(data: Any) -> str:
    return json.dumps(_prune(data), ensure_ascii=False, separators=(",", ":"))


def _prune(value: Any) -> Any:
    """Drop None / empty values so tool results stay small."""
    if isinstance(value, dict):
        return {k: _prune(v) for k, v in value.items() if v not in (None, "", [], {})}
    if isinstance(value, list):
        return [_prune(v) for v in value]
    return value


# ─────────────────────────────────────────────────────────────────────────────
# Context shared by tools in one chat session
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class ToolContext:
    cal: CalClient
    tz_name: str
    profile: dict[str, Any] = field(default_factory=dict)
    event_types: list[dict[str, Any]] = field(default_factory=list)
    clock: Callable[[], datetime] | None = None   # injectable for tests

    @property
    def tz(self) -> ZoneInfo:
        return tu.get_zone(self.tz_name)

    @property
    def hour12(self) -> bool:
        return self.profile.get("timeFormat") != 24

    @property
    def user_email(self) -> str | None:
        return self.profile.get("email")

    def now(self) -> datetime:
        if self.clock:
            return self.clock().astimezone(self.tz)
        return tu.now_in(self.tz)

    def find_event_type(self, event_type_id: int) -> dict[str, Any] | None:
        return next((et for et in self.event_types if et.get("id") == event_type_id), None)


# ─────────────────────────────────────────────────────────────────────────────
# Shaping helpers
# ─────────────────────────────────────────────────────────────────────────────

def short_title(title: str | None) -> str:
    """'30 Min Meeting between Ada Lovelace and Bob' → '30 Min Meeting'."""
    if not title:
        return "Meeting"
    head = title.split(" between ", 1)[0].strip()
    return head or title


def pick_meeting_url(b: dict[str, Any]) -> str | None:
    candidates = [b.get("meetingUrl"), b.get("location"), (b.get("metadata") or {}).get("videoCallUrl")]
    for c in candidates:
        if isinstance(c, str) and c.startswith(("http://", "https://")):
            return c
    return None


def _event_type_length(et: dict[str, Any]) -> int:
    return int(et.get("lengthInMinutes") or et.get("length") or 30)


def shape_event_type(et: dict[str, Any]) -> dict[str, Any]:
    desc = (et.get("description") or "").strip()
    return {
        "id": et.get("id"),
        "title": et.get("title"),
        "slug": et.get("slug"),
        "minutes": _event_type_length(et),
        "duration_options": et.get("lengthInMinutesOptions") or None,
        "hidden": bool(et.get("hidden")) or None,
        "description": (desc[:160] + "…") if len(desc) > 160 else desc,
    }


def _other_people(b: dict[str, Any], user_email: str | None) -> list[dict[str, str]]:
    people = []
    me = (user_email or "").lower()
    for a in b.get("attendees") or []:
        email = (a.get("email") or "").strip()
        if me and email.lower() == me:
            continue
        people.append({"name": a.get("name") or email, "email": email})
    return people


def _status(b: dict[str, Any]) -> str | None:
    """cal.com marks the old half of a reschedule as cancelled; call it what it is."""
    if b.get("status") == "cancelled" and b.get("rescheduledToUid"):
        return "rescheduled"
    return b.get("status")


def shape_booking(b: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    tz = ctx.tz
    start = tu.parse_api_datetime(b["start"])
    end = tu.parse_api_datetime(b["end"]) if b.get("end") else start + timedelta(minutes=int(b.get("duration") or 30))
    event_type = b.get("eventType") or {}
    meeting_url = pick_meeting_url(b)
    location = b.get("location")
    if isinstance(location, str) and (location == meeting_url or location.startswith("integrations:")):
        location = None
    desc = (b.get("description") or "").strip()
    return {
        "uid": b.get("uid"),
        "title": short_title(b.get("title")),
        "start": tu.local_iso(start, tz),
        "end": tu.local_iso(end, tz),
        "when": tu.fmt_range(start, end, tz, ctx.hour12),
        "minutes": int(b.get("duration") or (end - start).total_seconds() // 60),
        "status": _status(b),
        "event_type_id": event_type.get("id") or b.get("eventTypeId"),
        "with": _other_people(b, ctx.user_email),
        "guests": b.get("guests") or None,
        "meeting_url": meeting_url,
        "location": location if isinstance(location, str) else None,
        "description": (desc[:200] + "…") if len(desc) > 200 else desc,
    }


def booking_card_item(b: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    tz = ctx.tz
    start = tu.parse_api_datetime(b["start"])
    end = tu.parse_api_datetime(b["end"]) if b.get("end") else start
    local_start = start.astimezone(tz)
    people = _other_people(b, ctx.user_email)
    now = ctx.now()
    return {
        "uid": b.get("uid"),
        "title": short_title(b.get("title")),
        "date": local_start.date().isoformat(),
        "day_label": tu.relative_day_label(local_start.date(), now.date()),
        "day_full": tu.fmt_day(local_start.date()),
        "start_label": tu.fmt_time(start, tz, ctx.hour12),
        "time_label": tu.fmt_range(start, end, tz, ctx.hour12).split(" · ", 1)[-1],
        "people": [p["name"] for p in people],
        "emails": [p["email"] for p in people],
        "meeting_url": pick_meeting_url(b),
        "status": _status(b),
        "is_past": end < now,
        "is_now": start <= now < end,
    }


def _range_title(start_d: date, end_d: date, today: date) -> str:
    if start_d == end_d:
        rel = tu.relative_day_label(start_d, today)
        return rel if rel not in ("Today", "Tomorrow", "Yesterday") else f"{rel} · {tu.fmt_day(start_d)}"
    return f"{tu.fmt_day(start_d)} – {tu.fmt_day(end_d)}"


def _validate_email(value: str) -> bool:
    return bool(_EMAIL_RE.match(value.strip()))


# Reserved for documentation/testing (RFC 2606 / 6761): cal.com refuses them because they can't receive mail.
_RESERVED_DOMAINS = ("example.com", "example.org", "example.net")
_RESERVED_TLDS = (".example", ".test", ".invalid", ".localhost", ".local")


def _undeliverable(value: str) -> bool:
    domain = value.strip().rsplit("@", 1)[-1].lower().rstrip(".")
    return (domain in _RESERVED_DOMAINS or any(domain.endswith("." + d) for d in _RESERVED_DOMAINS)
            or domain.endswith(_RESERVED_TLDS))


# ─────────────────────────────────────────────────────────────────────────────
# The executor
# ─────────────────────────────────────────────────────────────────────────────

class ToolExecutor:
    def __init__(self, ctx: ToolContext) -> None:
        self.ctx = ctx

    # Public API ---------------------------------------------------------------

    def validate(self, name: str, raw_input: Any) -> tuple[_In | None, ToolOutcome | None]:
        model = _INPUT_MODELS.get(name)
        if model is None:
            return None, ToolOutcome.error(f"Unknown tool {name!r}.")
        if not isinstance(raw_input, dict):
            return None, ToolOutcome.error("Tool input must be a JSON object.",
                                           INVALID_JSON=json.dumps(raw_input, default=str))
        try:
            return model.model_validate(raw_input), None
        except ValidationError as exc:
            problems = "; ".join(f"{'.'.join(map(str, e['loc'])) or 'input'}: {e['msg']}" for e in exc.errors())
            return None, ToolOutcome.error(f"Invalid input — {problems}")

    async def run(self, name: str, raw_input: Any) -> ToolOutcome:
        """Run a read-only tool."""
        args, err = self.validate(name, raw_input)
        if err:
            return err
        try:
            if name == "list_bookings":
                return await self._list_bookings(args)  # type: ignore[arg-type]
            if name == "get_booking":
                return await self._get_booking(args)  # type: ignore[arg-type]
            if name == "find_available_slots":
                return await self._find_slots(args)  # type: ignore[arg-type]
            if name == "list_event_types":
                return await self._list_event_types()
            return ToolOutcome.error(f"{name} changes the calendar and must go through confirmation.")
        except CalAPIError as exc:
            return ToolOutcome.error(exc.message, status=exc.status_code)
        except ValueError as exc:
            return ToolOutcome.error(str(exc))

    async def prepare(self, name: str, raw_input: Any, tool_use_id: str) -> PreparedAction | ToolOutcome:
        """Validate a calendar change and build its preview, without changing anything."""
        args, err = self.validate(name, raw_input)
        if err:
            return err
        try:
            if name == "create_booking":
                return await self._prepare_create(args, tool_use_id)  # type: ignore[arg-type]
            if name == "reschedule_booking":
                return await self._prepare_reschedule(args, tool_use_id)  # type: ignore[arg-type]
            if name == "cancel_booking":
                return await self._prepare_cancel(args, tool_use_id)  # type: ignore[arg-type]
            return ToolOutcome.error(f"{name} is not a calendar-changing tool.")
        except CalAPIError as exc:
            return ToolOutcome.error(exc.message, status=exc.status_code)
        except ValueError as exc:
            return ToolOutcome.error(str(exc))

    async def execute(self, action: PreparedAction) -> ToolOutcome:
        try:
            if action.tool == "create_booking":
                return await self._execute_create(action)
            if action.tool == "reschedule_booking":
                return await self._execute_reschedule(action)
            if action.tool == "cancel_booking":
                return await self._execute_cancel(action)
            return ToolOutcome.error(f"Unknown action {action.tool!r}.")
        except CalAPIError as exc:
            card = {"kind": "result", "status": "failed", "title": f"Couldn't {action.verb.lower()}",
                    "lines": [action.title, exc.message]}
            return ToolOutcome(content=_dump({"error": exc.message, "status": exc.status_code}),
                               is_error=True, card=card)

    async def refresh_event_types(self) -> list[dict[str, Any]]:
        self.ctx.event_types = await self.ctx.cal.list_event_types()
        return self.ctx.event_types

    async def agenda(self, days: int = 7) -> dict[str, Any]:
        """Bookings from the start of today through `days` days, grouped for the sidebar."""
        ctx = self.ctx
        now = ctx.now()
        start, _ = tu.day_bounds(now.date(), ctx.tz)
        _, end = tu.day_bounds(now.date() + timedelta(days=days - 1), ctx.tz)
        bookings = await self._fetch_active(start, end)
        groups: dict[str, dict[str, Any]] = {}
        for b in bookings:
            item = booking_card_item(b, ctx)
            g = groups.setdefault(item["date"], {"date": item["date"], "label": item["day_label"],
                                                  "full": item["day_full"], "items": []})
            g["items"].append(item)
        return {"timezone": ctx.tz_name, "days": list(groups.values()), "count": len(bookings)}

    # Read-only tools ----------------------------------------------------------

    async def _fetch_active(self, start: datetime, end: datetime, statuses: list[str] | None = None,
                            drop_cancelled: bool = True) -> list[dict[str, Any]]:
        statuses = statuses or ["upcoming", "past", "unconfirmed"]
        raw = await self.ctx.cal.list_bookings(
            status=statuses, after_start=tu.to_utc_iso(start), before_end=tu.to_utc_iso(end), take=100,
        )
        seen: set[str] = set()
        out = []
        for b in raw:
            uid = b.get("uid")
            if not uid or uid in seen or not b.get("start"):
                continue
            if drop_cancelled and (b.get("status") or "").lower() in {"cancelled", "rejected"}:
                continue
            # Defensive: keep only bookings that actually overlap the window.
            s = tu.parse_api_datetime(b["start"])
            if s >= end:
                continue
            seen.add(uid)
            out.append(b)
        out.sort(key=lambda b: tu.parse_api_datetime(b["start"]))
        return out

    async def _list_bookings(self, args: ListBookingsIn) -> ToolOutcome:
        ctx = self.ctx
        now = ctx.now()
        today = now.date()
        status = args.status if args.status in {"active", "upcoming", "past", "cancelled", "unconfirmed"} else "active"

        if args.start_date:
            start_d = tu.parse_local_date(args.start_date)
        else:
            start_d = today - timedelta(days=7) if status == "past" else today
        if args.end_date:
            end_d = tu.parse_local_date(args.end_date)
        else:
            end_d = today if status == "past" else start_d + timedelta(days=6)
        if end_d < start_d:
            start_d, end_d = end_d, start_d
        if (end_d - start_d).days > MAX_LIST_WINDOW_DAYS:
            end_d = start_d + timedelta(days=MAX_LIST_WINDOW_DAYS)

        start, _ = tu.day_bounds(start_d, ctx.tz)
        _, end = tu.day_bounds(end_d, ctx.tz)
        status_map = {
            "active": (["upcoming", "past", "unconfirmed"], True),
            "upcoming": (["upcoming", "unconfirmed"], True),
            "past": (["past"], True),
            "cancelled": (["cancelled"], False),
            "unconfirmed": (["unconfirmed"], True),
        }
        statuses, drop_cancelled = status_map[status]
        bookings = await self._fetch_active(start, end, statuses, drop_cancelled)

        if args.attendee:
            needle = args.attendee.strip().lower()

            def matches(b: dict[str, Any]) -> bool:
                hay = [b.get("title") or ""]
                for a in b.get("attendees") or []:
                    hay += [a.get("name") or "", a.get("email") or ""]
                hay += list(b.get("guests") or [])
                return any(needle in h.lower() for h in hay)

            bookings = [b for b in bookings if matches(b)]

        shaped = [shape_booking(b, ctx) for b in bookings[:MAX_BOOKINGS_RETURNED]]
        result: dict[str, Any] = {
            "range": f"{start_d.isoformat()} to {end_d.isoformat()}",
            "status_filter": status,
            "count": len(bookings),
            "bookings": shaped,
        }
        if len(bookings) > MAX_BOOKINGS_RETURNED:
            result["note"] = f"Only the first {MAX_BOOKINGS_RETURNED} are listed; narrow the range to see more."
        if not bookings:
            result["note"] = "No bookings in this range."

        card = None
        if args.show_to_user:
            card = {
                "kind": "bookings",
                "title": _range_title(start_d, end_d, today),
                "subtitle": None if status == "active" else status.capitalize(),
                "items": [booking_card_item(b, ctx) for b in bookings[:MAX_BOOKINGS_RETURNED]],
                "multi_day": start_d != end_d,
            }
        return ToolOutcome.ok(result, card)

    async def _get_booking(self, args: GetBookingIn) -> ToolOutcome:
        b = await self.ctx.cal.get_booking(args.uid.strip())
        data = shape_booking(b, self.ctx)
        data["attendees_all"] = [{"name": a.get("name"), "email": a.get("email"), "timezone": a.get("timeZone")}
                                 for a in b.get("attendees") or []]
        if b.get("cancellationReason"):
            data["cancellation_reason"] = b["cancellationReason"]
        return ToolOutcome.ok(data)

    async def _list_event_types(self) -> ToolOutcome:
        ets = await self.refresh_event_types()
        return ToolOutcome.ok({"event_types": [shape_event_type(et) for et in ets]})

    async def _get_event_type(self, event_type_id: int) -> dict[str, Any] | None:
        et = self.ctx.find_event_type(event_type_id)
        if et is None:
            await self.refresh_event_types()
            et = self.ctx.find_event_type(event_type_id)
        return et

    async def _open_slots(self, event_type_id: int, start: datetime, end: datetime, duration: int | None,
                          reschedule_uid: str | None = None) -> list[datetime]:
        """Available slot starts within [start, end), as aware local datetimes."""
        ctx = self.ctx
        # Ask cal.com for whole local days (it is happiest with day ranges), then trim.
        q_start, _ = tu.day_bounds(start.astimezone(ctx.tz).date(), ctx.tz)
        _, q_end = tu.day_bounds((end - timedelta(seconds=1)).astimezone(ctx.tz).date(), ctx.tz)
        data = await ctx.cal.get_slots(
            event_type_id=event_type_id, start_utc=tu.to_utc_iso(q_start), end_utc=tu.to_utc_iso(q_end),
            time_zone=ctx.tz_name, duration=duration, booking_uid_to_reschedule=reschedule_uid,
        )
        out = []
        for slots in data.values():
            for s in slots:
                try:
                    dt = tu.parse_api_datetime(s["start"]).astimezone(ctx.tz)
                except (KeyError, ValueError):
                    continue
                if start <= dt < end:
                    out.append(dt)
        return sorted(set(out))

    async def _find_slots(self, args: FindSlotsIn) -> ToolOutcome:
        ctx = self.ctx
        tz = ctx.tz
        now = ctx.now()
        et = await self._get_event_type(args.event_type_id)
        if et is None:
            return ToolOutcome.error(
                f"No event type with id {args.event_type_id}.",
                available=[shape_event_type(e) for e in ctx.event_types],
            )
        start = tu.parse_range_bound(args.start, tz, is_end=False)
        end = tu.parse_range_bound(args.end, tz, is_end=True)
        if end <= now:
            return ToolOutcome.error("That window is already in the past.", now=tu.local_iso(now, tz))
        if start < now:
            start = now
        if end <= start:
            return ToolOutcome.error("The window's end must be after its start.")
        truncated = False
        if end - start > timedelta(days=MAX_SLOT_WINDOW_DAYS):
            end = start + timedelta(days=MAX_SLOT_WINDOW_DAYS)
            truncated = True

        duration = args.duration_minutes or _event_type_length(et)
        options = et.get("lengthInMinutesOptions") or []
        if args.duration_minutes and options and args.duration_minutes not in options:
            return ToolOutcome.error(f"{et.get('title')} can be {options} minutes long, not {args.duration_minutes}.")
        api_duration = args.duration_minutes if options else None

        slots = await self._open_slots(et["id"], start, end, api_duration, args.reschedule_booking_uid)
        # A slot must also *end* inside an explicit time window ("afternoon" = until 17:00).
        if not tu.is_date_only(args.end):
            slots = [s for s in slots if s + timedelta(minutes=duration) <= end]

        days = _group_slots(slots, tz, ctx.hour12, now.date())
        result: dict[str, Any] = {
            "event_type": {"id": et["id"], "title": et.get("title"), "minutes": duration},
            "timezone": ctx.tz_name,
            "window": f"{tu.local_iso(start, tz)} to {tu.local_iso(end, tz)}",
            "days": [{"date": d["date"], "day": d["full"], "times": [s["value"][11:] for s in d["slots"]]}
                     for d in days],
            "total": len(slots),
        }
        if truncated:
            result["note"] = f"Window capped at {MAX_SLOT_WINDOW_DAYS} days."
        if not slots:
            nxt = await self._next_opening(et["id"], end, api_duration, args.reschedule_booking_uid)
            result["note"] = "No open times in this window."
            if nxt:
                result["next_available"] = {"date": nxt["date"], "day": nxt["full"],
                                            "times": [s["value"][11:] for s in nxt["slots"][:8]]}
                days = [nxt]

        card = None
        if args.show_to_user:
            card = {
                "kind": "slots",
                "title": f"Open times · {et.get('title')}" if slots else f"Next opening · {et.get('title')}",
                "event_type_id": et["id"],
                "event_type_title": et.get("title"),
                "minutes": duration,
                "reschedule_uid": args.reschedule_booking_uid,
                "days": days[:7],
                "empty": not days,
            }
        return ToolOutcome.ok(result, card)

    async def _next_opening(self, event_type_id: int, after: datetime, duration: int | None,
                            reschedule_uid: str | None) -> dict[str, Any] | None:
        """First day with openings in the 14 days after `after` (used when a window is full)."""
        try:
            slots = await self._open_slots(event_type_id, after, after + timedelta(days=14), duration, reschedule_uid)
        except CalAPIError:
            return None
        if not slots:
            return None
        first_day = slots[0].date()
        days = _group_slots([s for s in slots if s.date() == first_day], self.ctx.tz, self.ctx.hour12,
                            self.ctx.now().date())
        return days[0] if days else None

    # Calendar-changing tools: prepare -----------------------------------------

    async def _check_slot(self, event_type_id: int, start: datetime, duration: int | None,
                          reschedule_uid: str | None = None) -> tuple[bool, list[str]]:
        """Is `start` bookable? Returns (ok, nearby alternatives as local 'HH:MM')."""
        tz = self.ctx.tz
        day_start, day_end = tu.day_bounds(start.astimezone(tz).date(), tz)
        try:
            slots = await self._open_slots(event_type_id, max(day_start, self.ctx.now()), day_end, duration,
                                           reschedule_uid)
        except CalAPIError as exc:
            # Availability lookup failed; let cal.com be the judge when the action runs.
            log.warning("slot check failed, continuing: %s", exc)
            return True, []
        target = start.astimezone(tu.UTC).replace(second=0, microsecond=0)
        if any(s.astimezone(tu.UTC).replace(second=0, microsecond=0) == target for s in slots):
            return True, []
        nearest = sorted(slots, key=lambda s: abs((s - start).total_seconds()))[:6]
        return False, [tu.local_iso(s, tz) for s in sorted(nearest)]

    async def _prepare_create(self, args: CreateBookingIn, tool_use_id: str) -> PreparedAction | ToolOutcome:
        ctx = self.ctx
        tz = ctx.tz
        email = args.attendee_email.strip()
        if not _validate_email(email):
            return ToolOutcome.error(f"{email!r} doesn't look like a valid email address. Ask the user for it.")
        if _undeliverable(email):
            return ToolOutcome.error(f"{email} is a placeholder address that can't receive mail, so cal.com would "
                                     "reject the booking. Ask the user for the attendee's real email.")
        bad_guests = [g for g in args.guests if not _validate_email(g) or _undeliverable(g)]
        if bad_guests:
            return ToolOutcome.error(f"Invalid guest email(s): {', '.join(bad_guests)}")
        if args.attendee_timezone and not tu.is_valid_zone(args.attendee_timezone):
            return ToolOutcome.error(f"Unknown time zone {args.attendee_timezone!r}; use an IANA name like "
                                     "Europe/London, or omit it.")

        et = await self._get_event_type(args.event_type_id)
        if et is None:
            return ToolOutcome.error(f"No event type with id {args.event_type_id}.",
                                     available=[shape_event_type(e) for e in ctx.event_types])
        options = et.get("lengthInMinutesOptions") or []
        length = _event_type_length(et)
        if args.duration_minutes and args.duration_minutes != length and args.duration_minutes not in options:
            allowed = options or [length]
            return ToolOutcome.error(
                f"'{et.get('title')}' is {'/'.join(map(str, allowed))} minutes; it can't be booked for "
                f"{args.duration_minutes}. Pick an event type with the right length.",
                event_types=[shape_event_type(e) for e in ctx.event_types],
            )
        duration = args.duration_minutes or length

        start = tu.parse_local_datetime(args.start, tz)
        if start <= ctx.now():
            return ToolOutcome.error("That start time is in the past.", now=tu.local_iso(ctx.now(), tz))

        ok, nearby = await self._check_slot(et["id"], start, args.duration_minutes if options else None)
        if not ok:
            return ToolOutcome.error(
                f"{tu.fmt_day(start)} at {tu.fmt_time(start, tz, ctx.hour12)} isn't available for "
                f"'{et.get('title')}'.",
                nearby_open_times=nearby or None,
                hint="Offer the user one of the nearby times, or search another window.",
            )

        end = start + timedelta(minutes=duration)
        lines = [
            f"{tu.fmt_range(start, end, tz, ctx.hour12)} {tu.tz_abbrev(start)}",
            f"With {args.attendee_name.strip()} <{email}>",
        ]
        if args.guests:
            lines.append("Guests: " + ", ".join(g.strip() for g in args.guests))
        if args.notes:
            lines.append(f"Notes: {args.notes.strip()}")
        lines.append("An invite will be emailed to the attendee.")
        payload: dict[str, Any] = {
            "eventTypeId": et["id"],
            "start": tu.to_utc_iso(start),
            "attendee": {
                "name": args.attendee_name.strip(),
                "email": email,
                "timeZone": args.attendee_timezone or ctx.tz_name,
                "language": "en",
            },
            "metadata": {"source": "calbot"},
        }
        if args.guests:
            payload["guests"] = [g.strip() for g in args.guests]
        if options and args.duration_minutes:
            payload["lengthInMinutes"] = args.duration_minutes
        if args.notes:
            payload["bookingFieldsResponses"] = {"notes": args.notes.strip()}
        return PreparedAction(
            tool="create_booking", tool_use_id=tool_use_id, verb="Book",
            title=f"{et.get('title')} with {args.attendee_name.strip()}", lines=lines, payload=payload,
        )

    async def _load_live_booking(self, uid: str) -> dict[str, Any] | ToolOutcome:
        b = await self.ctx.cal.get_booking(uid.strip())
        status = (b.get("status") or "").lower()
        if status in {"cancelled", "rejected"}:
            return ToolOutcome.error(f"'{short_title(b.get('title'))}' is already {status}.")
        if b.get("rescheduledToUid"):
            return ToolOutcome.error("That booking was already rescheduled; look up the new one.",
                                     new_uid=b.get("rescheduledToUid"))
        return b

    def _people_line(self, b: dict[str, Any]) -> str | None:
        people = _other_people(b, self.ctx.user_email)
        if not people:
            return None
        names = ", ".join(p["name"] for p in people[:4])
        more = f" +{len(people) - 4}" if len(people) > 4 else ""
        return f"With {names}{more}"

    async def _prepare_reschedule(self, args: RescheduleIn, tool_use_id: str) -> PreparedAction | ToolOutcome:
        ctx = self.ctx
        tz = ctx.tz
        loaded = await self._load_live_booking(args.uid)
        if isinstance(loaded, ToolOutcome):
            return loaded
        b = loaded
        old_start = tu.parse_api_datetime(b["start"])
        old_end = tu.parse_api_datetime(b["end"])
        duration = int(b.get("duration") or (old_end - old_start).total_seconds() // 60)
        new_start = tu.parse_local_datetime(args.new_start, tz)
        if new_start <= ctx.now():
            return ToolOutcome.error("The new time is in the past.", now=tu.local_iso(ctx.now(), tz))
        if new_start == old_start:
            return ToolOutcome.error("The booking is already at that time.")

        event_type_id = (b.get("eventType") or {}).get("id") or b.get("eventTypeId")
        if event_type_id:
            et = await self._get_event_type(int(event_type_id))
            api_duration = duration if et and et.get("lengthInMinutesOptions") else None
            if et is not None:
                ok, nearby = await self._check_slot(int(event_type_id), new_start, api_duration, b.get("uid"))
                if not ok:
                    return ToolOutcome.error(
                        f"{tu.fmt_day(new_start)} at {tu.fmt_time(new_start, tz, ctx.hour12)} isn't available.",
                        nearby_open_times=nearby or None,
                        hint="Offer one of the nearby times, or search another window.",
                    )

        new_end = new_start + timedelta(minutes=duration)
        lines = [
            f"From {tu.fmt_range(old_start, old_end, tz, ctx.hour12)}",
            f"To {tu.fmt_range(new_start, new_end, tz, ctx.hour12)} {tu.tz_abbrev(new_start)}",
        ]
        people = self._people_line(b)
        if people:
            lines.append(people)
        if args.reason:
            lines.append(f"Reason: {args.reason.strip()}")
        lines.append("Attendees will get an updated invite.")
        return PreparedAction(
            tool="reschedule_booking", tool_use_id=tool_use_id, verb="Reschedule",
            title=short_title(b.get("title")), lines=lines,
            payload={"uid": b["uid"], "start": tu.to_utc_iso(new_start), "reason": (args.reason or "").strip() or None},
        )

    async def _prepare_cancel(self, args: CancelIn, tool_use_id: str) -> PreparedAction | ToolOutcome:
        ctx = self.ctx
        loaded = await self._load_live_booking(args.uid)
        if isinstance(loaded, ToolOutcome):
            return loaded
        b = loaded
        start = tu.parse_api_datetime(b["start"])
        end = tu.parse_api_datetime(b["end"])
        if end <= ctx.now():
            return ToolOutcome.error("That meeting has already happened, so it can't be cancelled.")
        lines = [f"{tu.fmt_range(start, end, ctx.tz, ctx.hour12)} {tu.tz_abbrev(start.astimezone(ctx.tz))}"]
        people = self._people_line(b)
        if people:
            lines.append(people)
        if args.reason:
            lines.append(f"Reason: {args.reason.strip()}")
        lines.append("Attendees will be notified.")
        return PreparedAction(
            tool="cancel_booking", tool_use_id=tool_use_id, verb="Cancel", danger=True,
            title=short_title(b.get("title")), lines=lines,
            payload={"uid": b["uid"], "reason": (args.reason or "").strip() or None},
        )

    # Calendar-changing tools: execute -----------------------------------------

    async def _execute_create(self, action: PreparedAction) -> ToolOutcome:
        payload = dict(action.payload)
        try:
            created = await self.ctx.cal.create_booking(payload)
        except CalAPIError as exc:
            # Some event types remove the default "notes" field; retry without it.
            if "bookingFieldsResponses" in payload and exc.status_code == 400 and \
                    re.search(r"notes|bookingFieldsResponses", exc.message, re.I):
                payload.pop("bookingFieldsResponses")
                created = await self.ctx.cal.create_booking(payload)
            else:
                raise
        shaped = shape_booking(created, self.ctx) if created.get("start") else {"uid": created.get("uid")}
        pending = (created.get("status") or "").lower() == "pending"
        card = {
            "kind": "result",
            "status": "pending" if pending else "booked",
            "title": "Requested — needs confirmation" if pending else "Booked",
            "lines": [action.title, shaped.get("when", "")],
            "url": shaped.get("meeting_url"),
        }
        result = {"booked": True, "booking": shaped}
        if pending:
            result["note"] = "This event type requires confirmation; the booking is pending until accepted."
        return ToolOutcome.ok(result, card, calendar_changed=True)

    async def _execute_reschedule(self, action: PreparedAction) -> ToolOutcome:
        p = action.payload
        new = await self.ctx.cal.reschedule_booking(p["uid"], p["start"], p.get("reason"),
                                                    rescheduled_by=self.ctx.user_email)
        shaped = shape_booking(new, self.ctx) if new.get("start") else {"uid": new.get("uid")}
        card = {
            "kind": "result", "status": "rescheduled", "title": "Rescheduled",
            "lines": [action.title, shaped.get("when", "")], "url": shaped.get("meeting_url"),
        }
        return ToolOutcome.ok({"rescheduled": True, "old_uid": p["uid"], "booking": shaped}, card,
                              calendar_changed=True)

    async def _execute_cancel(self, action: PreparedAction) -> ToolOutcome:
        p = action.payload
        await self.ctx.cal.cancel_booking(p["uid"], p.get("reason") or "Cancelled by the organizer.")
        card = {"kind": "result", "status": "cancelled", "title": "Cancelled",
                "lines": [action.title, action.lines[0] if action.lines else ""]}
        return ToolOutcome.ok({"cancelled": True, "uid": p["uid"]}, card, calendar_changed=True)


def _group_slots(slots: list[datetime], tz: ZoneInfo, hour12: bool, today: date) -> list[dict[str, Any]]:
    days: dict[str, dict[str, Any]] = {}
    for s in slots:
        local = s.astimezone(tz)
        key = local.date().isoformat()
        d = days.setdefault(key, {"date": key, "label": tu.relative_day_label(local.date(), today),
                                  "full": tu.fmt_day(local.date()), "slots": []})
        if len(d["slots"]) < 32:
            d["slots"].append({"value": tu.local_iso(local, tz), "label": tu.fmt_time(local, tz, hour12)})
    return list(days.values())


async def run_concurrently(executor: ToolExecutor, calls: list[tuple[str, str, Any]]) -> dict[str, ToolOutcome]:
    """Run several read-only tool calls at once. `calls` = [(tool_use_id, name, input)]."""
    async def one(name: str, raw: Any) -> ToolOutcome:
        try:
            return await executor.run(name, raw)
        except Exception as exc:  # never let one tool crash the turn
            log.exception("tool %s crashed", name)
            return ToolOutcome.error(f"Internal error while running {name}: {exc.__class__.__name__}")

    results = await asyncio.gather(*(one(name, raw) for _, name, raw in calls))
    return {tid: res for (tid, _, _), res in zip(calls, results, strict=True)}

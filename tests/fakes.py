"""Test doubles: an in-memory cal.com v2 API and a scripted Claude client."""

from __future__ import annotations

import json
import uuid
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from urllib.parse import parse_qs
from zoneinfo import ZoneInfo

import httpx
from anthropic.types.beta import BetaMessage

UTC = timezone.utc
USER_TZ = "America/Los_Angeles"
LA = ZoneInfo(USER_TZ)
# Wednesday, Dec 16 2026, 11:00 AM Pacific
FIXED_NOW = datetime(2026, 12, 16, 11, 0, tzinfo=LA)

EVENT_TYPES = [
    {"id": 101, "title": "15 Min Meeting", "slug": "15min", "lengthInMinutes": 15, "description": "",
     "hidden": False},
    {"id": 102, "title": "30 Min Meeting", "slug": "30min", "lengthInMinutes": 30, "description": "",
     "hidden": False},
    {"id": 103, "title": "Flexible Chat", "slug": "chat", "lengthInMinutes": 30,
     "lengthInMinutesOptions": [30, 60], "description": "Pick a length", "hidden": False},
]

ME = {"id": 1, "username": "founder", "email": "founder@startup.dev", "name": "Ada Founder",
      "timeZone": USER_TZ, "timeFormat": 12, "weekStart": "Monday"}


def _z(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def _parse(s: str) -> datetime:
    s = s.strip()
    if len(s) == 10:
        return datetime.combine(date.fromisoformat(s), time.min, tzinfo=UTC)
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


class FakeCal:
    """Just enough of cal.com v2 to exercise every code path, with realistic shapes."""

    def __init__(self, now: datetime = FIXED_NOW) -> None:
        self.now = now
        self.bookings: dict[str, dict[str, Any]] = {}
        self.requests: list[httpx.Request] = []
        self.fail_next: dict[str, int] = {}

    # Helpers ------------------------------------------------------------------

    def add_booking(self, start_local: datetime, minutes: int = 30, title: str = "30 Min Meeting",
                    attendee: tuple[str, str] = ("Jane Doe", "jane@example.com"), status: str = "accepted",
                    event_type_id: int = 102) -> dict[str, Any]:
        uid = f"bk_{uuid.uuid4().hex[:8]}"
        end = start_local + timedelta(minutes=minutes)
        b = {
            "id": len(self.bookings) + 1, "uid": uid,
            "title": f"{title} between {ME['name']} and {attendee[0]}",
            "description": "", "status": status, "start": _z(start_local), "end": _z(end), "duration": minutes,
            "eventTypeId": event_type_id, "eventType": {"id": event_type_id, "slug": "x"},
            "location": "https://cal.com/video/" + uid, "meetingUrl": "https://cal.com/video/" + uid,
            "hosts": [{"id": 1, "name": ME["name"], "email": ME["email"], "username": "founder",
                       "timeZone": USER_TZ}],
            "attendees": [{"name": attendee[0], "email": attendee[1], "timeZone": "Europe/London",
                           "absent": False}],
            "guests": [], "absentHost": False, "createdAt": _z(self.now), "updatedAt": _z(self.now),
            "bookingFieldsResponses": {},
        }
        self.bookings[uid] = b
        return b

    def _busy(self, exclude_uid: str | None = None) -> list[tuple[datetime, datetime]]:
        return [(_parse(b["start"]), _parse(b["end"])) for b in self.bookings.values()
                if b["status"] in ("accepted", "pending") and b["uid"] != exclude_uid]

    def available(self, event_type_id: int, start: datetime, end: datetime, tz: ZoneInfo,
                  exclude_uid: str | None = None, duration: int | None = None) -> list[datetime]:
        et = next(e for e in EVENT_TYPES if e["id"] == event_type_id)
        length = duration or et["lengthInMinutes"]
        busy = self._busy(exclude_uid)
        out = []
        d = start.astimezone(tz).date()
        while datetime.combine(d, time.min, tzinfo=tz) < end:
            if d.weekday() < 5:
                t = datetime.combine(d, time(9, 0), tzinfo=tz)
                close = datetime.combine(d, time(17, 0), tzinfo=tz)
                while t + timedelta(minutes=length) <= close:
                    s_end = t + timedelta(minutes=length)
                    if t >= self.now and start <= t < end and not any(bs < s_end and t < be for bs, be in busy):
                        out.append(t)
                    t += timedelta(minutes=length)
            d += timedelta(days=1)
        return out

    # HTTP --------------------------------------------------------------------

    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self.handle)

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path.removeprefix("/v2")
        q = {k: v[0] for k, v in parse_qs(request.url.query.decode()).items()}
        key = f"{request.method} {path}"
        if self.fail_next.get(key):
            self.fail_next[key] -= 1
            return httpx.Response(503, json={"status": "error", "error": {"message": "temporarily unavailable"}})
        if request.headers.get("authorization") != "Bearer cal_test_key":
            return httpx.Response(401, json={"status": "error", "error": {"code": "Unauthorized",
                                                                         "message": "Invalid API key"}})
        body = json.loads(request.content) if request.content else {}

        if key == "GET /me":
            return httpx.Response(200, json={"status": "success", "data": ME})
        if key == "GET /event-types":
            assert request.headers.get("cal-api-version") == "2024-06-14"
            return httpx.Response(200, json={"status": "success", "data": EVENT_TYPES})
        if key == "GET /slots":
            assert request.headers.get("cal-api-version") == "2024-09-04"
            tz = ZoneInfo(q.get("timeZone", "UTC"))
            slots = self.available(int(q["eventTypeId"]), _parse(q["start"]), _parse(q["end"]), tz,
                                   q.get("bookingUidToReschedule"), int(q["duration"]) if "duration" in q else None)
            data: dict[str, list[dict[str, str]]] = {}
            for s in slots:
                data.setdefault(s.date().isoformat(), []).append({"start": s.isoformat(timespec="milliseconds")})
            return httpx.Response(200, json={"status": "success", "data": data})
        if key == "GET /bookings":
            assert request.headers.get("cal-api-version") == "2024-08-13"
            statuses = set((q.get("status") or "").split(",")) - {""}
            out = []
            for b in self.bookings.values():
                s, e = _parse(b["start"]), _parse(b["end"])
                tags = set()
                if b["status"] == "cancelled":
                    tags.add("cancelled")
                elif e >= self.now:
                    tags.add("upcoming")
                    if b["status"] == "pending":
                        tags.add("unconfirmed")
                else:
                    tags.add("past")
                if statuses and not (tags & statuses):
                    continue
                if "afterStart" in q and s < _parse(q["afterStart"]):
                    continue
                if "beforeEnd" in q and e > _parse(q["beforeEnd"]):
                    continue
                out.append(b)
            out.sort(key=lambda b: b["start"])
            return httpx.Response(200, json={"status": "success", "data": out, "pagination": {}})
        if request.method == "GET" and path.startswith("/bookings/"):
            uid = path.split("/")[2]
            if uid not in self.bookings:
                return httpx.Response(404, json={"status": "error", "error": {"message": f"Booking {uid} not found"}})
            return httpx.Response(200, json={"status": "success", "data": self.bookings[uid]})
        if key == "POST /bookings":
            start = _parse(body["start"])
            et = next((e for e in EVENT_TYPES if e["id"] == body["eventTypeId"]), None)
            if not et:
                return httpx.Response(404, json={"status": "error", "error": {"message": "Event type not found"}})
            minutes = body.get("lengthInMinutes") or et["lengthInMinutes"]
            if start not in self.available(et["id"], start, start + timedelta(minutes=1), LA, duration=minutes):
                return httpx.Response(400, json={"status": "error", "error": {
                    "code": "BadRequestException",
                    "message": "User either already has booking at this time or is not available"}})
            att = body["attendee"]
            b = self.add_booking(start.astimezone(LA), minutes, et["title"], (att["name"], att["email"]),
                                 event_type_id=et["id"])
            return httpx.Response(201, json={"status": "success", "data": b})
        if request.method == "POST" and path.endswith("/cancel"):
            uid = path.split("/")[2]
            b = self.bookings[uid]
            b["status"] = "cancelled"
            b["cancellationReason"] = body.get("cancellationReason")
            return httpx.Response(200, json={"status": "success", "data": b})
        if request.method == "POST" and path.endswith("/reschedule"):
            uid = path.split("/")[2]
            old = self.bookings[uid]
            start = _parse(body["start"]).astimezone(LA)
            new = self.add_booking(start, old["duration"], old["title"].split(" between ")[0],
                                   (old["attendees"][0]["name"], old["attendees"][0]["email"]),
                                   event_type_id=old["eventType"]["id"])
            new["rescheduledFromUid"] = uid
            old["status"] = "cancelled"
            old["rescheduledToUid"] = new["uid"]
            return httpx.Response(201, json={"status": "success", "data": new})
        return httpx.Response(404, json={"status": "error", "error": {"message": f"no route {key}"}})


# ─────────────────────────────────────────────────────────────────────────────
# Scripted Claude
# ─────────────────────────────────────────────────────────────────────────────

class _Ev:
    def __init__(self, **kw: Any) -> None:
        self.__dict__.update(kw)


class _FakeStream:
    def __init__(self, message: BetaMessage) -> None:
        self.message = message

    async def __aenter__(self) -> _FakeStream:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None

    def __aiter__(self):
        return self._events()

    async def _events(self):
        for block in self.message.content:
            yield _Ev(type="content_block_start", content_block=block)
            if block.type == "text":
                # stream in two chunks, like the real thing
                mid = len(block.text) // 2
                for part in (block.text[:mid], block.text[mid:]):
                    if part:
                        yield _Ev(type="text", text=part)
            yield _Ev(type="content_block_stop")

    async def get_final_message(self) -> BetaMessage:
        return self.message


def make_message(*blocks: tuple, stop_reason: str | None = None) -> BetaMessage:
    """make_message(("text", "hi"), ("tool", "list_bookings", {...}))"""
    content: list[dict[str, Any]] = [{"type": "thinking", "thinking": "", "signature": "sig"}]
    has_tool = False
    for b in blocks:
        if b[0] == "text":
            content.append({"type": "text", "text": b[1]})
        elif b[0] == "tool":
            has_tool = True
            content.append({"type": "tool_use", "id": f"toolu_{uuid.uuid4().hex[:10]}", "name": b[1], "input": b[2]})
    return BetaMessage.model_validate({
        "id": f"msg_{uuid.uuid4().hex[:8]}", "type": "message", "role": "assistant", "model": "claude-opus-5-5",
        "content": content, "stop_reason": stop_reason or ("tool_use" if has_tool else "end_turn"),
        "stop_sequence": None, "usage": {"input_tokens": 10, "output_tokens": 5},
    })


class FakeLLM:
    """Stands in for `anthropic.AsyncAnthropic`; returns scripted messages in order."""

    def __init__(self, script: list[BetaMessage | Exception]) -> None:
        self.script = list(script)
        self.calls: list[dict[str, Any]] = []
        outer = self

        class _Messages:
            def stream(self, **params: Any) -> _FakeStream:
                # Snapshot what was sent (the history list keeps growing afterwards).
                outer.calls.append({**params, "messages": list(params["messages"])})
                if not outer.script:
                    raise AssertionError("FakeLLM ran out of scripted responses")
                nxt = outer.script.pop(0)
                if isinstance(nxt, Exception):
                    raise nxt
                return _FakeStream(nxt)

        class _Beta:
            messages = _Messages()

        self.beta = _Beta()

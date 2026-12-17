import json
from datetime import datetime

import pytest

from fakes import LA

from calbot.tools import PreparedAction, ToolOutcome, short_title


def j(outcome: ToolOutcome) -> dict:
    return json.loads(outcome.content)


# ── list_bookings ────────────────────────────────────────────────────────────

async def test_list_bookings_today_shows_local_times_and_hides_cancelled(executor, fake_cal):
    fake_cal.add_booking(datetime(2026, 12, 16, 9, 0, tzinfo=LA), title="Standup")        # earlier today
    fake_cal.add_booking(datetime(2026, 12, 16, 15, 0, tzinfo=LA), attendee=("Sam", "sam@x.io"))
    gone = fake_cal.add_booking(datetime(2026, 12, 16, 16, 0, tzinfo=LA))
    gone["status"] = "cancelled"
    fake_cal.add_booking(datetime(2026, 12, 17, 10, 0, tzinfo=LA))                          # tomorrow

    out = await executor.run("list_bookings", {"start_date": "2026-12-16", "end_date": "2026-12-16",
                                               "show_to_user": True})
    data = j(out)
    assert not out.is_error
    assert data["count"] == 2
    first, second = data["bookings"]
    assert first["title"] == "Standup" and first["start"] == "2026-12-16T09:00"
    assert second["when"] == "Wed, Dec 16 · 3:00 – 3:30 PM"
    assert second["with"] == [{"name": "Sam", "email": "sam@x.io"}]
    card = out.card
    assert card["kind"] == "bookings" and card["title"] == "Today · Wed, Dec 16"
    assert card["items"][0]["is_past"] is True and card["items"][1]["is_past"] is False


async def test_list_bookings_lookup_has_no_card_and_filters_by_attendee(executor, fake_cal):
    fake_cal.add_booking(datetime(2026, 12, 17, 10, 0, tzinfo=LA), attendee=("Sarah Lee", "sarah@acme.com"))
    fake_cal.add_booking(datetime(2026, 12, 17, 11, 0, tzinfo=LA), attendee=("Tom", "tom@acme.com"))
    out = await executor.run("list_bookings", {"attendee": "sarah", "show_to_user": False})
    assert out.card is None
    assert [b["with"][0]["name"] for b in j(out)["bookings"]] == ["Sarah Lee"]


async def test_list_bookings_rejects_bad_dates(executor):
    out = await executor.run("list_bookings", {"start_date": "next thursday", "show_to_user": True})
    assert out.is_error and "YYYY-MM-DD" in j(out)["error"]


# ── find_available_slots ─────────────────────────────────────────────────────

async def test_slots_for_thursday_afternoon_stay_inside_window(executor):
    out = await executor.run("find_available_slots", {
        "event_type_id": 102, "start": "2026-12-17T12:00", "end": "2026-12-17T17:00", "show_to_user": True})
    data = j(out)
    times = data["days"][0]["times"]
    assert times[0] == "12:00" and times[-1] == "16:30"   # last slot must *end* by 17:00
    assert out.card["kind"] == "slots" and out.card["days"][0]["slots"][0]["label"] == "12:00 PM"


async def test_slots_window_in_past_is_clamped_to_now(executor):
    out = await executor.run("find_available_slots", {
        "event_type_id": 102, "start": "2026-12-16", "end": "2026-12-16", "show_to_user": False})
    times = j(out)["days"][0]["times"]
    assert times[0] == "11:00"   # FIXED_NOW is 11:00; nothing earlier is offered


async def test_full_window_reports_next_opening(executor, fake_cal):
    # Saturday has no availability in the fake → the tool looks ahead.
    out = await executor.run("find_available_slots", {
        "event_type_id": 102, "start": "2026-12-19", "end": "2026-12-19", "show_to_user": True})
    data = j(out)
    assert data["total"] == 0
    assert data["next_available"]["date"] == "2026-12-21"
    assert out.card["title"].startswith("Next opening")


async def test_unknown_event_type(executor):
    out = await executor.run("find_available_slots", {
        "event_type_id": 999, "start": "2026-12-17", "end": "2026-12-17", "show_to_user": False})
    assert out.is_error and "999" in j(out)["error"]


async def test_invalid_input_is_reported_not_raised(executor):
    out = await executor.run("find_available_slots", {"event_type_id": "abc", "show_to_user": True})
    assert out.is_error and "Invalid input" in j(out)["error"]


# ── create_booking ───────────────────────────────────────────────────────────

async def test_prepare_create_builds_preview_and_utc_payload(executor):
    prepared = await executor.prepare("create_booking", {
        "event_type_id": 102, "start": "2026-12-17T13:00", "attendee_name": "Jordan Candidate",
        "attendee_email": "jordan@mail.com", "notes": "Intro — Senior Engineer"}, "toolu_1")
    assert isinstance(prepared, PreparedAction)
    assert prepared.verb == "Book" and prepared.title == "30 Min Meeting with Jordan Candidate"
    assert prepared.lines[0] == "Thu, Dec 17 · 1:00 – 1:30 PM PST"
    assert prepared.payload["start"] == "2026-12-17T21:00:00Z"
    assert prepared.payload["attendee"] == {"name": "Jordan Candidate", "email": "jordan@mail.com",
                                            "timeZone": "America/Los_Angeles", "language": "en"}
    assert prepared.payload["bookingFieldsResponses"] == {"notes": "Intro — Senior Engineer"}


async def test_prepare_create_rejects_taken_slot_with_alternatives(executor, fake_cal):
    fake_cal.add_booking(datetime(2026, 12, 17, 13, 0, tzinfo=LA))
    out = await executor.prepare("create_booking", {
        "event_type_id": 102, "start": "2026-12-17T13:00", "attendee_name": "J", "attendee_email": "j@x.io"}, "t")
    assert isinstance(out, ToolOutcome) and out.is_error
    data = j(out)
    assert "isn't available" in data["error"]
    assert "2026-12-17T13:30" in data["nearby_open_times"]


async def test_prepare_create_validates_email_and_past(executor):
    bad = await executor.prepare("create_booking", {
        "event_type_id": 102, "start": "2026-12-17T13:00", "attendee_name": "J", "attendee_email": "nope"}, "t")
    assert bad.is_error and "email" in j(bad)["error"]
    past = await executor.prepare("create_booking", {
        "event_type_id": 102, "start": "2026-12-16T09:00", "attendee_name": "J", "attendee_email": "j@x.io"}, "t")
    assert past.is_error and "past" in j(past)["error"]


@pytest.mark.parametrize("addr", ["jordan@example.com", "a@mail.example.org", "x@corp.test", "y@host.invalid"])
async def test_prepare_create_rejects_placeholder_domains(executor, addr):
    # Found in live testing: cal.com answers 400 "This email address cannot receive mail" for these.
    out = await executor.prepare("create_booking", {
        "event_type_id": 102, "start": "2026-12-17T13:00", "attendee_name": "J", "attendee_email": addr}, "t")
    assert out.is_error and "real email" in j(out)["error"]


async def test_prepare_create_rejects_wrong_duration(executor):
    out = await executor.prepare("create_booking", {
        "event_type_id": 101, "start": "2026-12-17T13:00", "attendee_name": "J", "attendee_email": "j@x.io",
        "duration_minutes": 45}, "t")
    assert out.is_error and "15" in j(out)["error"]


async def test_execute_create_posts_and_returns_receipt(executor, fake_cal):
    prepared = await executor.prepare("create_booking", {
        "event_type_id": 103, "start": "2026-12-18T10:00", "attendee_name": "Kim", "attendee_email": "kim@x.io",
        "duration_minutes": 60, "guests": ["cto@startup.dev"]}, "t")
    assert isinstance(prepared, PreparedAction)
    assert prepared.payload["lengthInMinutes"] == 60
    out = await executor.execute(prepared)
    assert not out.is_error and out.calendar_changed
    post = [r for r in fake_cal.requests if r.method == "POST"][-1]
    body = json.loads(post.content)
    assert body["start"] == "2026-12-18T18:00:00Z" and body["guests"] == ["cto@startup.dev"]
    assert post.headers["cal-api-version"] == "2024-08-13"
    assert out.card["status"] == "booked"
    assert j(out)["booking"]["when"] == "Fri, Dec 18 · 10:00 – 11:00 AM"


# ── reschedule / cancel ──────────────────────────────────────────────────────

async def test_reschedule_flow(executor, fake_cal):
    b = fake_cal.add_booking(datetime(2026, 12, 16, 15, 0, tzinfo=LA), attendee=("Sam", "sam@x.io"))
    prepared = await executor.prepare("reschedule_booking", {"uid": b["uid"], "new_start": "2026-12-16T16:30"}, "t")
    assert isinstance(prepared, PreparedAction)
    assert prepared.lines[0] == "From Wed, Dec 16 · 3:00 – 3:30 PM"
    assert prepared.lines[1] == "To Wed, Dec 16 · 4:30 – 5:00 PM PST"
    slot_req = [r for r in fake_cal.requests if r.url.path.endswith("/slots")][-1]
    assert slot_req.url.params["bookingUidToReschedule"] == b["uid"]

    out = await executor.execute(prepared)
    assert not out.is_error
    body = json.loads([r for r in fake_cal.requests if r.url.path.endswith("/reschedule")][-1].content)
    assert body == {"start": "2026-12-17T00:30:00Z", "rescheduledBy": "founder@startup.dev"}
    assert j(out)["old_uid"] == b["uid"] and j(out)["booking"]["start"] == "2026-12-16T16:30"


async def test_reschedule_to_own_current_slot_neighbour_is_allowed(executor, fake_cal):
    # An off-grid 15:15–15:45 meeting moved to 15:30 overlaps its own current time; that only works
    # because the availability check passes bookingUidToReschedule.
    b = fake_cal.add_booking(datetime(2026, 12, 17, 15, 15, tzinfo=LA))
    prepared = await executor.prepare("reschedule_booking", {"uid": b["uid"], "new_start": "2026-12-17T15:30"}, "t")
    assert isinstance(prepared, PreparedAction)


async def test_reschedule_cancelled_booking_is_refused(executor, fake_cal):
    b = fake_cal.add_booking(datetime(2026, 12, 17, 15, 0, tzinfo=LA))
    b["status"] = "cancelled"
    out = await executor.prepare("reschedule_booking", {"uid": b["uid"], "new_start": "2026-12-17T16:00"}, "t")
    assert out.is_error and "already cancelled" in j(out)["error"]


async def test_cancel_flow(executor, fake_cal):
    b = fake_cal.add_booking(datetime(2026, 12, 17, 15, 0, tzinfo=LA), attendee=("Sam", "sam@x.io"))
    prepared = await executor.prepare("cancel_booking", {"uid": b["uid"], "reason": "Flight moved"}, "t")
    assert isinstance(prepared, PreparedAction) and prepared.danger
    assert "With Sam" in prepared.lines
    out = await executor.execute(prepared)
    assert not out.is_error and fake_cal.bookings[b["uid"]]["status"] == "cancelled"
    assert fake_cal.bookings[b["uid"]]["cancellationReason"] == "Flight moved"


async def test_cancel_past_meeting_is_refused(executor, fake_cal):
    b = fake_cal.add_booking(datetime(2026, 12, 16, 9, 0, tzinfo=LA))
    out = await executor.prepare("cancel_booking", {"uid": b["uid"]}, "t")
    assert out.is_error and "already happened" in j(out)["error"]


async def test_cancel_unknown_booking(executor):
    out = await executor.prepare("cancel_booking", {"uid": "missing"}, "t")
    assert out.is_error and "not found" in j(out)["error"]


async def test_agenda_groups_by_day(executor, fake_cal):
    fake_cal.add_booking(datetime(2026, 12, 16, 15, 0, tzinfo=LA))
    fake_cal.add_booking(datetime(2026, 12, 18, 9, 0, tzinfo=LA))
    data = await executor.agenda(7)
    assert [d["label"] for d in data["days"]] == ["Today", "Fri, Dec 18"]
    assert data["count"] == 2


def test_short_title():
    assert short_title("30 Min Meeting between Ada and Bob") == "30 Min Meeting"
    assert short_title(None) == "Meeting"


def test_rescheduled_away_booking_is_not_reported_as_cancelled(ctx):
    # Found in live testing: cal.com marks the old half of a reschedule as "cancelled".
    from calbot.tools import booking_card_item, shape_booking
    b = {"uid": "old", "title": "15 min meeting between Ada Founder and Priya", "status": "cancelled",
         "rescheduledToUid": "new", "start": "2026-12-17T23:00:00.000Z", "end": "2026-12-17T23:15:00.000Z",
         "duration": 15, "attendees": [{"name": "Priya", "email": "p@x.io"}]}
    assert shape_booking(b, ctx)["status"] == "rescheduled"
    assert booking_card_item(b, ctx)["status"] == "rescheduled"
    assert shape_booking({**b, "rescheduledToUid": None}, ctx)["status"] == "cancelled"

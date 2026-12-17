import httpx
import pytest

from calbot.calcom import CalAPIError, CalClient


async def test_sends_auth_and_version_headers(cal_client, fake_cal):
    await cal_client.list_bookings(status=["upcoming"])
    req = fake_cal.requests[-1]
    assert req.headers["authorization"] == "Bearer cal_test_key"
    assert req.headers["cal-api-version"] == "2024-08-13"
    assert req.url.params["status"] == "upcoming"
    assert req.url.params["sortStart"] == "asc"

    await cal_client.get_slots(event_type_id=102, start_utc="2026-12-17T00:00:00Z", end_utc="2026-12-18T00:00:00Z",
                               time_zone="America/Los_Angeles")
    req = fake_cal.requests[-1]
    assert req.headers["cal-api-version"] == "2024-09-04"
    assert "duration" not in req.url.params  # None values are not sent


async def test_get_me_and_event_types(cal_client):
    me = await cal_client.get_me()
    assert me["username"] == "founder"
    ets = await cal_client.list_event_types()
    assert [e["id"] for e in ets] == [101, 102, 103]


async def test_slots_are_grouped_by_day(cal_client):
    data = await cal_client.get_slots(event_type_id=102, start_utc="2026-12-17T08:00:00Z",
                                      end_utc="2026-12-18T08:00:00Z", time_zone="America/Los_Angeles")
    assert list(data) == ["2026-12-17"]
    assert data["2026-12-17"][0]["start"].startswith("2026-12-17T09:00:00.000-08:00")


async def test_error_body_becomes_readable_message(fake_cal):
    http = httpx.AsyncClient(transport=fake_cal.transport())
    bad = CalClient("wrong", "https://api.cal.com/v2", http=http)
    with pytest.raises(CalAPIError) as exc:
        await bad.get_me()
    assert exc.value.status_code == 401
    assert "Invalid API key" in exc.value.message
    assert "CAL_API_KEY" in exc.value.message
    await http.aclose()


async def test_get_retries_transient_failures(cal_client, fake_cal):
    fake_cal.fail_next["GET /me"] = 1
    me = await cal_client.get_me()
    assert me["email"] == "founder@startup.dev"


async def test_write_is_not_retried_on_server_error(cal_client, fake_cal):
    fake_cal.fail_next["POST /bookings"] = 1
    with pytest.raises(CalAPIError) as exc:
        await cal_client.create_booking({"start": "2026-12-17T17:00:00Z", "eventTypeId": 102,
                                         "attendee": {"name": "X", "email": "x@y.z", "timeZone": "UTC"}})
    assert exc.value.status_code == 503
    assert not any(b for b in fake_cal.bookings.values())


async def test_missing_booking_raises_404(cal_client):
    with pytest.raises(CalAPIError) as exc:
        await cal_client.get_booking("nope")
    assert exc.value.status_code == 404

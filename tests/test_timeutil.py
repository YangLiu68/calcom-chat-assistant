from datetime import date, datetime
from zoneinfo import ZoneInfo

import pytest

from calbot import timeutil as tu

LA = ZoneInfo("America/Los_Angeles")


def test_naive_local_datetime_is_interpreted_in_user_zone():
    dt = tu.parse_local_datetime("2026-12-17T15:00", LA)
    assert dt.tzinfo == LA
    assert tu.to_utc_iso(dt) == "2026-12-17T23:00:00Z"


def test_offset_datetime_is_respected():
    dt = tu.parse_local_datetime("2026-12-17T15:00:00Z", LA)
    assert tu.local_iso(dt, LA) == "2026-12-17T07:00"


def test_space_separator_and_date_only_rejected():
    assert tu.local_iso(tu.parse_local_datetime("2026-12-17 09:30", LA), LA) == "2026-12-17T09:30"
    with pytest.raises(ValueError):
        tu.parse_local_datetime("2026-12-17", LA)
    with pytest.raises(ValueError):
        tu.parse_local_datetime("Thursday 3pm", LA)


def test_range_bounds_cover_whole_days():
    start = tu.parse_range_bound("2026-12-17", LA, is_end=False)
    end = tu.parse_range_bound("2026-12-17", LA, is_end=True)
    assert (end - start).total_seconds() == 24 * 3600


def test_day_bounds_across_dst_change():
    start, end = tu.day_bounds(date(2026, 3, 8), LA)  # spring forward: 23-hour day
    assert (end.astimezone(tu.UTC) - start.astimezone(tu.UTC)).total_seconds() == 23 * 3600
    assert tu.to_utc_iso(start) == "2026-03-08T08:00:00Z" and tu.to_utc_iso(end) == "2026-03-09T07:00:00Z"


def test_formatting():
    s = datetime(2026, 12, 17, 15, 0, tzinfo=LA)
    e = datetime(2026, 12, 17, 15, 30, tzinfo=LA)
    assert tu.fmt_range(s, e, LA) == "Thu, Dec 17 · 3:00 – 3:30 PM"
    assert tu.fmt_range(s, e, LA, hour12=False) == "Thu, Dec 17 · 15:00 – 15:30"
    m = datetime(2026, 12, 17, 11, 30, tzinfo=LA)
    assert tu.fmt_range(m, s, LA) == "Thu, Dec 17 · 11:30 AM – 3:00 PM"
    assert tu.relative_day_label(date(2026, 12, 17), date(2026, 12, 16)) == "Tomorrow"
    assert tu.tz_abbrev(s) == "PST"


def test_cheatsheet_maps_weekdays_to_dates():
    sheet = tu.calendar_cheatsheet(datetime(2026, 12, 16, 9, 0, tzinfo=LA), 3)
    assert sheet == "Thu Dec 17 = 2026-12-17, Fri Dec 18 = 2026-12-18, Sat Dec 19 = 2026-12-19"


def test_zone_validation():
    assert tu.is_valid_zone("Europe/London")
    assert not tu.is_valid_zone("Mars/Olympus")
    assert tu.get_zone("Mars/Olympus").key == "UTC"

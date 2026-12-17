"""Time-zone aware parsing and formatting helpers.

The model works in the user's *local wall-clock time* (e.g. "2026-12-17T15:00");
cal.com wants UTC. All conversions happen here, in code, so the model never has
to do offset arithmetic.
"""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

UTC = timezone.utc

_DATE_ONLY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def get_zone(name: str | None, fallback: str = "UTC") -> ZoneInfo:
    """Return a ZoneInfo for `name`, falling back to `fallback` if it is unknown."""
    for candidate in (name, fallback, "UTC"):
        if not candidate:
            continue
        try:
            return ZoneInfo(candidate)
        except (ZoneInfoNotFoundError, ValueError):
            continue
    return ZoneInfo("UTC")


def is_valid_zone(name: str | None) -> bool:
    if not name:
        return False
    try:
        ZoneInfo(name)
        return True
    except (ZoneInfoNotFoundError, ValueError):
        return False


def is_date_only(value: str) -> bool:
    return bool(_DATE_ONLY.match(value.strip()))


def parse_api_datetime(value: str) -> datetime:
    """Parse an ISO-8601 timestamp returned by cal.com (always offset-aware)."""
    dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt


def parse_local_datetime(value: str, tz: ZoneInfo) -> datetime:
    """Parse a datetime the model sent us.

    Naive values ("2026-12-17T15:00") are interpreted in `tz`; values with an
    explicit offset or "Z" are respected and converted to `tz`.
    """
    raw = value.strip().replace(" ", "T", 1) if "T" not in value else value.strip()
    if is_date_only(raw):
        raise ValueError(f"expected a date and time, got only a date: {value!r}")
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(
            f"could not read {value!r} as a date-time; use the format YYYY-MM-DDTHH:MM"
        ) from exc
    if dt.tzinfo is None:
        return dt.replace(tzinfo=tz)
    return dt.astimezone(tz)


def parse_local_date(value: str) -> date:
    try:
        return date.fromisoformat(value.strip()[:10])
    except ValueError as exc:
        raise ValueError(f"could not read {value!r} as a date; use YYYY-MM-DD") from exc


def parse_range_bound(value: str, tz: ZoneInfo, *, is_end: bool) -> datetime:
    """Parse the start/end of a search window: a date (whole day) or a date-time."""
    if is_date_only(value):
        d = parse_local_date(value)
        if is_end:
            return datetime.combine(d + timedelta(days=1), time.min, tzinfo=tz)
        return datetime.combine(d, time.min, tzinfo=tz)
    return parse_local_datetime(value, tz)


def day_bounds(d: date, tz: ZoneInfo) -> tuple[datetime, datetime]:
    """[start, end) of a local calendar day, as aware datetimes in `tz`."""
    start = datetime.combine(d, time.min, tzinfo=tz)
    end = datetime.combine(d + timedelta(days=1), time.min, tzinfo=tz)
    return start, end


def to_utc_iso(dt: datetime) -> str:
    """Format as the UTC ISO-8601 string cal.com expects, e.g. 2026-12-17T23:00:00Z."""
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def local_iso(dt: datetime, tz: ZoneInfo) -> str:
    """Local wall-clock ISO without offset, e.g. 2026-12-17T15:00 (what the model uses)."""
    return dt.astimezone(tz).strftime("%Y-%m-%dT%H:%M")


def fmt_time(dt: datetime, tz: ZoneInfo, hour12: bool = True) -> str:
    local = dt.astimezone(tz)
    if not hour12:
        return local.strftime("%H:%M")
    hour = local.hour % 12 or 12
    suffix = "AM" if local.hour < 12 else "PM"
    return f"{hour}:{local.minute:02d} {suffix}"


def fmt_day(dt_or_date: datetime | date, tz: ZoneInfo | None = None) -> str:
    """'Thu, Dec 17'."""
    if isinstance(dt_or_date, datetime):
        d = dt_or_date.astimezone(tz).date() if tz else dt_or_date.date()
    else:
        d = dt_or_date
    return f"{d.strftime('%a')}, {d.strftime('%b')} {d.day}"


def relative_day_label(d: date, today: date) -> str:
    delta = (d - today).days
    if delta == 0:
        return "Today"
    if delta == 1:
        return "Tomorrow"
    if delta == -1:
        return "Yesterday"
    return fmt_day(d)


def fmt_range(start: datetime, end: datetime, tz: ZoneInfo, hour12: bool = True) -> str:
    """'Thu, Dec 17 · 3:00 – 3:30 PM'."""
    s, e = start.astimezone(tz), end.astimezone(tz)
    if hour12 and (s.hour < 12) == (e.hour < 12) and s.date() == e.date():
        s_txt = fmt_time(s, tz, True).rsplit(" ", 1)[0]
    else:
        s_txt = fmt_time(s, tz, hour12)
    e_txt = fmt_time(e, tz, hour12)
    if s.date() != e.date():
        return f"{fmt_day(s)} {fmt_time(s, tz, hour12)} – {fmt_day(e)} {e_txt}"
    return f"{fmt_day(s)} · {s_txt} – {e_txt}"


def utc_offset_label(dt: datetime) -> str:
    off = dt.utcoffset() or timedelta(0)
    total = int(off.total_seconds() // 60)
    sign = "+" if total >= 0 else "-"
    total = abs(total)
    return f"UTC{sign}{total // 60:02d}:{total % 60:02d}"


def tz_abbrev(dt: datetime) -> str:
    name = dt.tzname() or ""
    # Some zones only have numeric abbreviations ("+08"); show a UTC offset instead.
    if not name or name[0] in "+-":
        return utc_offset_label(dt)
    return name


def detect_local_zone() -> str | None:
    """Best-effort IANA name of this machine's time zone (for the CLI)."""
    import os

    env = os.environ.get("TZ")
    if env and is_valid_zone(env.lstrip(":")):
        return env.lstrip(":")
    try:
        target = os.path.realpath("/etc/localtime")
        marker = "zoneinfo/"
        if marker in target:
            name = target.split(marker, 1)[1]
            if is_valid_zone(name):
                return name
    except OSError:
        pass
    return None


def now_in(tz: ZoneInfo) -> datetime:
    return datetime.now(tz)


def calendar_cheatsheet(now: datetime, days: int = 14) -> str:
    """'Thu Dec 17 = 2026-12-17, Fri Dec 18 = 2026-12-18, …' — removes weekday→date guesswork."""
    today = now.date()
    parts = []
    for i in range(1, days + 1):
        d = today + timedelta(days=i)
        parts.append(f"{d.strftime('%a %b')} {d.day} = {d.isoformat()}")
    return ", ".join(parts)

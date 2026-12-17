"""`python -m calbot.doctor` — check that cal.com and Claude are reachable with your credentials.

Read-only: it never creates, changes or cancels anything.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from datetime import timedelta

import anthropic

from . import timeutil as tu
from .calcom import CalAPIError, CalClient
from .config import ConfigError, load_settings

OK, FAIL, WARN = "\033[32m✓\033[0m", "\033[31m✗\033[0m", "\033[33m!\033[0m"


async def run() -> int:
    logging.basicConfig(level=logging.ERROR)
    problems = 0
    try:
        settings = load_settings()
    except ConfigError as exc:
        print(f"{FAIL} {exc}")
        return 1
    print(f"{OK} Config loaded (model {settings.model}, effort {settings.effort})")

    cal = CalClient(settings.cal_api_key, settings.cal_api_base)
    try:
        me = await cal.get_me()
        print(f"{OK} cal.com: signed in as {me.get('name')} <{me.get('email')}> · time zone {me.get('timeZone')}")
        ets = await cal.list_event_types()
        if ets:
            titles = ", ".join(f"{e.get('title')} ({e.get('lengthInMinutes')}m)" for e in ets[:6])
            print(f"{OK} cal.com: {len(ets)} event type(s): {titles}")
            tz = tu.get_zone(me.get("timeZone"))
            start = tu.now_in(tz)
            slots = await cal.get_slots(event_type_id=ets[0]["id"], start_utc=tu.to_utc_iso(start),
                                        end_utc=tu.to_utc_iso(start + timedelta(days=7)),
                                        time_zone=me.get("timeZone") or "UTC")
            n = sum(len(v) for v in slots.values())
            mark = OK if n else WARN
            print(f"{mark} cal.com: {n} open slot(s) for '{ets[0].get('title')}' in the next 7 days"
                  + ("" if n else " — check your availability schedule in cal.com"))
        else:
            print(f"{WARN} cal.com: no event types — create one in cal.com so meetings can be booked")
        upcoming = await cal.list_bookings(status=["upcoming"], take=50)
        print(f"{OK} cal.com: {len(upcoming)} upcoming booking(s)")
    except CalAPIError as exc:
        print(f"{FAIL} cal.com: {exc.message}")
        problems += 1
    finally:
        await cal.aclose()

    try:
        client = anthropic.AsyncAnthropic()
        msg = await client.messages.create(
            model=settings.model, max_tokens=2048, output_config={"effort": "low"},
            messages=[{"role": "user", "content": "Reply with the single word: ready"}],
        )
        text = "".join(b.text for b in msg.content if b.type == "text").strip()
        print(f"{OK} Claude: {settings.model} answered “{text[:40]}”")
    except anthropic.AuthenticationError:
        print(f"{FAIL} Claude: credentials rejected — run `ant auth login` or set ANTHROPIC_API_KEY")
        problems += 1
    except anthropic.APIStatusError as exc:
        print(f"{FAIL} Claude: API error {exc.status_code}: {getattr(exc, 'message', exc)}")
        problems += 1
    except Exception as exc:  # missing credentials, network, …
        if "authentication" in str(exc).lower():
            print(f"{FAIL} Claude: no credentials found — run `ant auth login` or set ANTHROPIC_API_KEY in .env")
        else:
            print(f"{FAIL} Claude: {exc.__class__.__name__}: {exc}")
        problems += 1

    print("\nAll good — run `python -m calbot` to start." if not problems else f"\n{problems} problem(s) found.")
    return 1 if problems else 0


def main() -> None:
    sys.exit(asyncio.run(run()))


if __name__ == "__main__":
    main()

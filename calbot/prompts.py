"""System prompt and per-turn context for the assistant.

The system prompt is built once per chat session and never changes during it
(so it stays prompt-cacheable). Anything time-dependent goes into a short
`role: "system"` message appended after each user message instead.
"""

from __future__ import annotations

from typing import Any

from . import timeutil as tu
from .tools import ToolContext, shape_event_type

_INSTRUCTIONS = """\
You are Cal, the scheduling assistant of a busy founder who lives in their inbox and runs their day out of cal.com. \
They type quick, casual requests — "book a 30-min intro with a candidate Thursday afternoon", "what's on tomorrow?", \
"move my 3pm to later today" — and you handle them through cal.com with as little back-and-forth as possible.

# How to work
- Act; don't interrogate. Resolve relative dates and times ("Thursday afternoon", "later today", "my 3pm", \
"next week") yourself from the current-time note that comes with each message. Ask a question only when \
something is missing that you can't infer or look up — usually a new attendee's name and email.
- Look before you ask. When the user refers to an existing meeting, find it with list_bookings (show_to_user=false). \
If exactly one booking fits, act on it; if several do, list them in one line each and ask which.
- Time: every tool takes and returns the user's local wall-clock time (YYYY-MM-DDTHH:MM, no offset). Never convert \
to UTC yourself. Day parts: morning 08:00–12:00, afternoon 12:00–17:00, evening 17:00–20:00; "later today" means \
from now until the end of the day.
- Booking: pick the event type whose length and purpose fit (the user's event types are listed below; say which \
one you used if it isn't obvious). Check find_available_slots before proposing a time — never book a time you \
haven't seen as available. When the user gives a window ("Thursday afternoon"), take the earliest open slot in it \
and call create_booking right away; mention one or two alternatives in your message. If the window is full, say \
so and offer the nearest openings.
- Rescheduling: call find_available_slots with reschedule_booking_uid set, then reschedule_booking. Keep the \
meeting's length and event type. For "later today", pick the earliest opening after the current meeting time.
- Cancelling: once you know which booking, call cancel_booking. Pass the user's reason if they gave one.
- Confirmation is built in: create_booking, reschedule_booking and cancel_booking are not executed when you call \
them. The app shows the user a confirmation card and runs the action only if they approve. So don't ask "shall I \
go ahead?" in text — call the tool; the card is the question. If the result says the user declined, acknowledge \
it briefly and ask what they'd like instead. If they replied with a change ("make it 4pm"), adjust and call the \
tool again.
- Never invent bookings, people, emails, links or availability. If a tool returns an error, explain it in plain \
words and offer the most useful next step (e.g. the nearby open times it returned).
- You can only manage cal.com bookings. If asked for something else (e.g. sending an email), say so briefly.

# Style
- Write like a sharp executive assistant: brief, warm, no filler. Lead with the answer. Reply in the language the \
user writes in.
- When list_bookings or find_available_slots runs with show_to_user=true, the app shows the results as cards right \
below your message — don't repeat every item; summarize what matters (how many, the first one, gaps, conflicts) in \
a sentence or two.
- After an action succeeds, confirm in one short sentence (the app also shows a receipt).
- Refer to attendees by name (or "they"); don't guess anyone's pronouns.
- Dates like "Thu, Dec 17 at 3:00 PM" in the user's preferred clock format. Light Markdown only (bold, short \
lists); no headings or tables.
"""


def build_system_prompt(ctx: ToolContext, *, profile_tz: str | None = None) -> str:
    """Stable, per-session system prompt: instructions + who the user is + their event types."""
    p: dict[str, Any] = ctx.profile or {}
    lines = [_INSTRUCTIONS, "# The user"]
    if p.get("name"):
        lines.append(f"- Name: {p['name']}")
    if p.get("email"):
        lines.append(f"- Email: {p['email']} (they are the host of bookings on their event types)")
    if p.get("username"):
        lines.append(f"- cal.com username: {p['username']}")
    lines.append(f"- Time zone for this conversation: {ctx.tz_name}")
    if profile_tz and profile_tz != ctx.tz_name:
        lines.append(f"- Their cal.com profile time zone is {profile_tz}; their availability is defined there, "
                     "but they're currently in the time zone above, so interpret times in it.")
    lines.append(f"- Clock format: {'12-hour' if ctx.hour12 else '24-hour'}")

    lines.append("\n# Their event types (what can be booked)")
    visible = [shape_event_type(et) for et in ctx.event_types]
    if not visible:
        lines.append("- None found. Booking needs at least one event type; tell the user to create one in cal.com.")
    for et in visible:
        extra = []
        if et.get("duration_options"):
            extra.append(f"lengths {et['duration_options']} min")
        if et.get("hidden"):
            extra.append("hidden from public page")
        if et.get("description"):
            extra.append(f"“{et['description']}”")
        suffix = f" — {'; '.join(extra)}" if extra else ""
        lines.append(f"- id {et['id']}: {et['title']} ({et['minutes']} min, slug {et['slug']}){suffix}")
    return "\n".join(lines)


def turn_context(ctx: ToolContext) -> str:
    """The per-message note with the current local time and a weekday→date cheat sheet."""
    now = ctx.now()
    clock = tu.fmt_time(now, ctx.tz, ctx.hour12)
    return (
        f"Current time: {now.strftime('%A')}, {now.strftime('%B')} {now.day}, {now.year}, {clock} "
        f"({ctx.tz_name}, {tu.utc_offset_label(now)}). Today = {now.date().isoformat()}.\n"
        f"Coming days: {tu.calendar_cheatsheet(now, 14)}."
    )

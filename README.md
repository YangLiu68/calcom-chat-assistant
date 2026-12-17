# Cal — chat with your cal.com calendar

A conversational scheduling assistant for a busy founder who lives in their inbox and runs their day out of
cal.com. No forms, no menus — just type:

- *"book a 30-min intro with a candidate Thursday afternoon"*
- *"what's on my calendar tomorrow?"*
- *"move my 3pm to later today"*
- *"cancel the call with Sarah, I'm flying"*

…and it's handled, in a web chat UI (streaming, mobile-friendly, dark mode) or in the terminal.

Built with Python · FastAPI · Claude (Anthropic Messages API with tool use) · cal.com API v2.

## Demo

![Live demo: see tomorrow, book a candidate intro, move a meeting, cancel one](docs/demo.gif)

**[▶ Full-quality video (MP4, 48 s)](docs/demo.mp4)** · recorded against a **real cal.com account and Claude
Opus 5.5** — nothing mocked. Every frame is a screenshot of the live app; pauses are close to real time.

What happens in the video:

| Time | The user types | What the assistant does |
|---|---|---|
| 0:00 | *What's on my calendar tomorrow?* | Reads the bookings from cal.com, shows them as a card, and sums up the day in one line. |
| 0:08 | *Book a 30-min intro with a candidate Thursday afternoon* | Checks open slots **before** asking anything, picks the earliest one (12:30 PM, right after an existing call), then asks only for the candidate's name and email. |
| 0:14 | *Alex Kim, …@gmail.com* | Validates the email and re-checks the slot, then shows a confirmation card. One click on **Book it** creates the booking, cal.com emails the invite, and the "Next 7 days" sidebar updates itself. |
| 0:24 | *Move my 3pm tomorrow to later that day* | Works out which meeting "my 3pm" is, finds the first free time after it (3:30 PM), and asks for confirmation. The user just types *yes*. |
| 0:35 | *Cancel my 10am with Sam, something came up* | Finds the meeting, passes the reason on to the attendee, confirms, cancels. |

<sub>Attendees in the demo are Gmail "+" aliases of the account owner, so no real person was emailed. The test
bookings were cancelled afterwards.</sub>

---

## What it can do

| Action | How it works |
|---|---|
| **Book** | Works out the event type from the length/purpose you mention, finds the earliest open slot in the window you gave ("Thursday afternoon"), and asks only for what it can't infer — usually the attendee's name and email. Optional guests and notes. |
| **See** | "What's on tomorrow / this week / next Monday?", "when am I free Friday?", "what did I have last week?", "anything unconfirmed?" — shown as cards with join links. |
| **Cancel** | Finds the meeting you mean ("my 3pm", "the call with Sarah"), confirms, cancels; attendees are notified. |
| **Reschedule** | Finds the meeting, checks availability (excluding the meeting's own current slot), confirms, moves it; attendees get an updated invite. |

## The experience

- **One question at most.** Relative dates and times ("Thursday afternoon", "later today", "my 3pm") are resolved
  by the assistant. It looks things up before asking.
- **Nothing that emails other people happens without your OK.** Every booking, cancellation and reschedule shows a
  confirmation card: one click to approve. Or just type "yes". Or reply "make it 4pm instead" and it adjusts and
  re-proposes. (Can be switched off with `CALBOT_REQUIRE_CONFIRMATION=false`.)
- **No confirm-then-fail.** Before you're asked to confirm, the request is validated against live availability.
  If the slot is taken you immediately get the nearest open times instead.
- **Tap instead of type.** Open times are clickable chips; booking cards and the "Next 7 days" sidebar have
  Join / Reschedule / Cancel buttons. The sidebar refreshes itself after every change.
- **Time zones done right.** Uses your browser's time zone (falls back to your cal.com profile), your 12/24-hour
  preference, and is DST-safe. The model never does UTC arithmetic — code does.
- **Fast feel.** Responses stream token by token, with live step indicators ("Checking your calendar ✓").
  Measured on the live API: 2–4 s per message, and about 1–2 cents per message thanks to prompt caching.

| See your day | Confirm before anything is booked | Booked — sidebar updates itself |
|---|---|---|
| ![Tomorrow's meetings as a card with a one-line summary](docs/screenshots/1-see-your-day.jpg) | ![Booking confirmation card](docs/screenshots/2-confirm-booking.jpg) | ![Booking receipt and refreshed sidebar](docs/screenshots/3-booked.jpg) |
| **"Move my 3pm" — confirm the new time** | **Moved; attendee gets an updated invite** | **Cancelled with a reason** |
| ![Reschedule confirmation card](docs/screenshots/4-confirm-reschedule.jpg) | ![Reschedule receipt](docs/screenshots/5-rescheduled.jpg) | ![Cancellation receipt](docs/screenshots/6-cancelled.jpg) |

## Quick start

Requires Python 3.10+.

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env          # then fill it in (see below)
python -m calbot.doctor       # read-only check of both credentials
python -m calbot              # web UI → http://localhost:8000
python -m calbot.cli          # …or chat in the terminal
```

Or with Docker (set `ANTHROPIC_API_KEY` in `.env`, since `ant auth login` isn't available inside a container):

```bash
docker build -t calbot . && docker run --rm -p 127.0.0.1:8000:8000 --env-file .env calbot
```

**Credentials**

1. **cal.com** — create an account, then *Settings → Developer → API Keys → Add*. Put it in `.env` as
   `CAL_API_KEY=cal_live_…`. Make sure you have at least one event type (new accounts get *15/30 Min Meeting*) and
   an availability schedule.
2. **Claude** — either run `ant auth login` once (browser sign-in to the Claude Console, no key to copy; install
   the CLI with `brew install anthropics/tap/ant`), or set `ANTHROPIC_API_KEY` in `.env`.

`python -m calbot.doctor` confirms both work: it reads your cal.com profile, event types, open slots and upcoming
bookings, and sends Claude a one-word ping. It never changes anything.

## Configuration (`.env`)

| Variable | Default | Notes |
|---|---|---|
| `CAL_API_KEY` | — | Required. |
| `ANTHROPIC_API_KEY` | — | Or use `ant auth login`. |
| `CALBOT_MODEL` | `claude-opus-5-5` | Any current Claude model; `claude-sonnet-5-5` or `claude-haiku-5-5` cost less. |
| `CALBOT_EFFORT` | `medium` | `low` is snappier; `high` thinks harder. |
| `CALBOT_TIMEZONE` | browser → cal.com profile | Force an IANA zone, e.g. `Europe/Berlin`. |
| `CALBOT_REQUIRE_CONFIRMATION` | `true` | `false` executes changes without the confirm step. |
| `CALBOT_HOST` / `CALBOT_PORT` | `127.0.0.1` / `8000` | |
| `CAL_API_BASE` | `https://api.cal.com/v2` | For self-hosted cal.com. |

## How it works

```
 Browser (static/app.js)                 Terminal (cli.py)
        │  POST /api/chat → Server-Sent Events      │
        ▼                                           ▼
 FastAPI (server.py) ───────────────▶ Assistant (agent.py) ──── streaming ───▶ Claude (Messages API + tools)
                                            │   ▲
                         tool calls         ▼   │  results / confirmation previews
                                     ToolExecutor (tools.py)
                                            │
                                            ▼
                                     CalClient (calcom.py) ─────────────────▶ cal.com API v2
```

| File | Role |
|---|---|
| `calbot/agent.py` | Conversation engine: streams Claude, runs the tool loop, pauses for approval, keeps history valid. |
| `calbot/tools.py` | The 7 tools Claude can call, input validation, availability pre-checks, previews and UI cards. |
| `calbot/calcom.py` | Async cal.com v2 client (pinned `cal-api-version` per endpoint, readable errors, safe retries). |
| `calbot/prompts.py` | System prompt (per session) and the per-message time note. |
| `calbot/timeutil.py` | Local ⇄ UTC conversion, formatting, DST-safe day bounds. |
| `calbot/server.py` | JSON + SSE API and the static single-page UI. |
| `calbot/static/` | The web UI — plain HTML/CSS/JS, no build step. |
| `calbot/cli.py`, `calbot/doctor.py` | Terminal chat; credential check. |

**Tools given to Claude:** `list_bookings`, `get_booking`, `find_available_slots`, `create_booking`,
`reschedule_booking`, `cancel_booking`, `list_event_types`.

### Design decisions

1. **A hand-written tool loop with an approval gate.** Read-only tools run immediately (several in parallel when
   Claude asks for them together). The three tools that change the calendar go through
   `prepare()` → *confirmation card* → `execute()`. While a confirmation is open, the turn is paused; the user's
   click, a typed "yes"/"no", or a free-text change is turned into the matching `tool_result` and the loop
   resumes. Claude is told the card *is* the confirmation, so it doesn't also ask in prose.
2. **Validate before asking.** `prepare()` checks the event type, duration, email format, "not in the past",
   booking status, and re-checks the exact slot against `/v2/slots` (with `bookingUidToReschedule` when moving a
   meeting). Failures go straight back to Claude with nearby open times, so the user sees an alternative instead
   of a doomed confirmation.
3. **The model speaks local wall-clock time.** Tool inputs/outputs are `2026-12-17T15:00` in the user's zone;
   `timeutil.py` does all UTC conversion. Every user message is accompanied by a short system note with the
   current local time and a weekday→date cheat-sheet for the next 14 days, which removes the classic
   "which date is next Thursday?" error.
4. **Text for judgement, cards for data.** `list_bookings` and `find_available_slots` take a `show_to_user` flag:
   when the user asked to see something, results render as cards and Claude just summarises what matters; when
   Claude is only looking something up (e.g. to find "my 3pm"), nothing is shown.
5. **Cache-friendly, append-only history.** The system prompt (instructions, profile, event types) is fixed per
   session; time-dependent context is appended as mid-conversation `system` messages, and full assistant
   content (thinking blocks included) is appended unchanged. That keeps prompt caching effective and the history
   valid for the API. If a model doesn't support mid-conversation system messages, they're folded into the user
   turn automatically.
6. **Robust by default.** Each turn runs as a background task, so a closed browser tab can't leave the
   conversation half-written; interrupted tool rounds are repaired; cal.com GETs retry on 429/5xx while writes
   never retry on server errors (no double bookings); Claude errors become friendly messages; policy refusals
   fall back to Anthropic's default fallback model.

## Tests

```bash
pytest           # 81 tests, ~1s, no network
ruff check calbot tests
```

The suite runs against an in-memory cal.com v2 emulator (`tests/fakes.py`) and a scripted Claude client, covering
time zones and DST, request headers and bodies, availability checks, every confirm / decline / "make it 4pm"
path, parallel tool calls, refusals and API errors, and the HTTP/SSE endpoints. CI runs it on Python 3.10 and 3.12.

### Live end-to-end testing

Beyond the offline suite, every flow was run against the **real cal.com API v2 and Claude Opus 5.5**, and the
resulting bookings were checked directly through the cal.com API (status, times, `rescheduledToUid`,
`cancellationReason`):

| Scenario | Result |
|---|---|
| "What's on my calendar tomorrow?" (empty day, and a day with 3 meetings) | ✅ correct list and summary |
| "When am I free Thursday afternoon?" | ✅ matches cal.com's own availability (respects the 2-hour minimum notice) |
| Book a 30-min candidate intro "Thursday afternoon" → asks for name/email → confirm | ✅ booked at the earliest free slot; invite emailed |
| Book a 15-min call "tomorrow at 3pm" in one message | ✅ booked without extra questions |
| "Move my 3pm to later that day" → confirm | ✅ moved; old booking linked to the new one |
| "Cancel the call with Priya, she can't make it" → confirm | ✅ cancelled; reason stored and sent to the attendee |
| Attendee email on a domain that can't receive mail | ✅ caught before the confirmation card (bug found live, see below) |
| Terminal client (`python -m calbot.cli`) | ✅ same answers as the web UI |
| Clean install on Python 3.10 and 3.12 (`pip install .`) | ✅ tests pass; GitHub Actions CI green |

Live testing caught two things the emulator couldn't, both now fixed and covered by regression tests:

- cal.com rejects attendee addresses that can't receive mail (e.g. `@example.com`) with a 400 *after* the user has
  confirmed. The assistant now catches placeholder domains before showing the confirmation card.
- After a reschedule, cal.com keeps the old booking as `cancelled` (with `rescheduledToUid`). It is now reported as
  "moved", not "cancelled".

## Limitations and next steps

- **Single user, in-memory sessions** — it's a personal local app. Multi-user would add auth, persisted
  conversations and per-user cal.com OAuth instead of an API key.
- **cal.com bookings only.** Events that live only in a connected Google/Outlook calendar aren't listed (the
  bookings API doesn't expose them), though cal.com does respect them as busy time when offering slots.
- **Attendee emails must be deliverable** — cal.com checks this; placeholders are caught before confirmation.
- **Booking titles come from the event type** (cal.com's API doesn't take a per-booking title); context such as
  "candidate intro" goes into the invite's notes.
- Ideas: create a booking straight from an email thread ("book whoever emailed me about the role"), a daily
  digest, webhooks for live sidebar updates, and seated/recurring-series management.

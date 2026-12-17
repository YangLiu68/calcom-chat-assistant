import json
from datetime import datetime

import pytest
from fakes import FIXED_NOW, LA, FakeLLM, make_message

from calbot.agent import Assistant, classify_reply


async def collect(agen):
    return [ev async for ev in agen]


def types(events):
    return [e["type"] for e in events]


@pytest.fixture
def make_assistant(settings, cal_client):
    def _make(script, **overrides):
        s = settings if not overrides else type(settings)(**{**settings.__dict__, **overrides})
        llm = FakeLLM(script)
        return Assistant(s, cal_client, llm=llm, clock=lambda: FIXED_NOW), llm
    return _make


async def test_session_context(make_assistant):
    assistant, _ = make_assistant([])
    session = await assistant.create_session(tz_hint="America/Los_Angeles")
    assert session.ctx.tz_name == "America/Los_Angeles"
    assert "id 102: 30 Min Meeting (30 min, slug 30min)" in session.system_prompt
    assert "Ada Founder" in session.system_prompt


async def test_invalid_tz_hint_falls_back_to_profile(make_assistant):
    assistant, _ = make_assistant([])
    session = await assistant.create_session(tz_hint="Not/AZone")
    assert session.ctx.tz_name == "America/Los_Angeles"


async def test_read_only_turn(make_assistant, fake_cal):
    fake_cal.add_booking(datetime(2026, 12, 17, 10, 0, tzinfo=LA), attendee=("Sam", "sam@x.io"))
    assistant, llm = make_assistant([
        make_message(("tool", "list_bookings", {"start_date": "2026-12-17", "end_date": "2026-12-17",
                                                "show_to_user": True})),
        make_message(("text", "One meeting tomorrow: **Sam at 10:00 AM**.")),
    ])
    session = await assistant.create_session()
    events = await collect(assistant.send(session, "what's on tomorrow?"))

    assert types(events) == ["tool_start", "tool_end", "card", "text", "text"]
    assert events[2]["card"]["items"][0]["people"] == ["Sam"]
    assert "".join(e["text"] for e in events if e["type"] == "text") == "One meeting tomorrow: **Sam at 10:00 AM**."

    # History: user, system note, assistant(tool_use), user(tool_result), assistant(text)
    roles = [m["role"] for m in session.messages]
    assert roles == ["user", "system", "assistant", "user", "assistant"]
    assert "Current time: Wednesday, December 16, 2026, 11:00 AM" in session.messages[1]["content"]
    assert "Thu Dec 17 = 2026-12-17" in session.messages[1]["content"]

    # The second request carries the tool_result for the first request's tool_use.
    second = llm.calls[1]
    tool_use = session.messages[2]["content"][-1]
    result_block = second["messages"][3]["content"][0]
    assert result_block["tool_use_id"] == tool_use.id
    assert json.loads(result_block["content"])["count"] == 1
    # Thinking blocks are passed back untouched.
    assert session.messages[2]["content"][0].type == "thinking"


async def test_request_shape(make_assistant):
    assistant, llm = make_assistant([make_message(("text", "Hi!"))])
    session = await assistant.create_session()
    await collect(assistant.send(session, "hello"))
    p = llm.calls[0]
    assert p["model"] == "claude-opus-5-5"
    assert p["thinking"] == {"type": "adaptive"}
    assert p["output_config"] == {"effort": "medium"}
    assert p["fallbacks"] == "default" and p["betas"] == ["server-side-fallback-2026-07-01"]
    assert p["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert [t["name"] for t in p["tools"]][:3] == ["list_bookings", "get_booking", "find_available_slots"]
    # Cache breakpoint is on the last user block in the request...
    assert p["messages"][0]["content"][-1]["cache_control"] == {"type": "ephemeral"}
    assert p["messages"][1]["role"] == "system"
    # ...but stored history is never mutated (append-only).
    assert "cache_control" not in session.messages[0]["content"][-1]


async def test_booking_requires_confirmation_then_executes(make_assistant, fake_cal):
    assistant, llm = make_assistant([
        make_message(("text", "Thursday 1:00 PM is open."),
                     ("tool", "create_booking", {"event_type_id": 102, "start": "2026-12-17T13:00",
                                                 "attendee_name": "Jordan", "attendee_email": "jordan@mail.com"})),
        make_message(("text", "Done — Jordan is booked for Thu 1:00 PM.")),
    ])
    session = await assistant.create_session()
    events = await collect(assistant.send(session, "book a 30 min intro with Jordan (jordan@mail.com) thu afternoon"))
    confirm = [e for e in events if e["type"] == "confirm"]
    assert confirm and confirm[0]["actions"][0]["title"] == "30 Min Meeting with Jordan"
    assert session.pending is not None
    assert not fake_cal.bookings, "nothing may be created before approval"
    assert len(llm.calls) == 1

    events = await collect(assistant.confirm(session, confirm[0]["pending_id"], approve=True))
    assert "calendar_changed" in types(events)
    receipt = next(e for e in events if e["type"] == "card")["card"]
    assert receipt["status"] == "booked"
    assert len(fake_cal.bookings) == 1
    assert session.pending is None
    # Claude got the real result and wrapped up.
    result_msg = llm.calls[1]["messages"][-1]
    assert result_msg["role"] == "user" and json.loads(result_msg["content"][0]["content"])["booked"] is True


async def test_typed_yes_approves(make_assistant, fake_cal):
    b = fake_cal.add_booking(datetime(2026, 12, 17, 15, 0, tzinfo=LA))
    assistant, llm = make_assistant([
        make_message(("tool", "cancel_booking", {"uid": b["uid"]})),
        make_message(("text", "Cancelled.")),
    ])
    session = await assistant.create_session()
    await collect(assistant.send(session, "cancel my 3pm tomorrow"))
    assert session.pending
    events = await collect(assistant.send(session, "yes please"))
    assert events[0] == {"type": "confirm_resolved", "pending_id": events[0]["pending_id"], "approved": True}
    assert fake_cal.bookings[b["uid"]]["status"] == "cancelled"


async def test_reply_with_change_declines_and_forwards_text(make_assistant, fake_cal):
    assistant, llm = make_assistant([
        make_message(("tool", "create_booking", {"event_type_id": 102, "start": "2026-12-17T13:00",
                                                 "attendee_name": "Jordan", "attendee_email": "jordan@mail.com"})),
        make_message(("tool", "create_booking", {"event_type_id": 102, "start": "2026-12-17T16:00",
                                                 "attendee_name": "Jordan", "attendee_email": "jordan@mail.com"})),
    ])
    session = await assistant.create_session()
    await collect(assistant.send(session, "book jordan thursday afternoon"))
    first_pending = session.pending.id
    events = await collect(assistant.send(session, "make it 4pm instead"))
    assert events[0]["approved"] is False
    sent = llm.calls[1]["messages"]
    # tool_result first, then the user's words, then the time note
    user_msg = sent[-2]
    assert user_msg["content"][0]["type"] == "tool_result"
    assert json.loads(user_msg["content"][0]["content"])["executed"] is False
    assert user_msg["content"][1] == {"type": "text", "text": "make it 4pm instead",
                                      "cache_control": {"type": "ephemeral"}}
    assert sent[-1]["role"] == "system"
    # A fresh confirmation for the new time.
    assert session.pending and session.pending.id != first_pending
    assert "4:00 – 4:30 PM" in session.pending.actions[0].lines[0]
    assert not fake_cal.bookings


async def test_decline_button(make_assistant, fake_cal):
    b = fake_cal.add_booking(datetime(2026, 12, 17, 15, 0, tzinfo=LA))
    assistant, llm = make_assistant([
        make_message(("tool", "cancel_booking", {"uid": b["uid"]})),
        make_message(("text", "No problem, I left it as is.")),
    ])
    session = await assistant.create_session()
    events = await collect(assistant.send(session, "cancel my 3pm tomorrow"))
    pid = next(e for e in events if e["type"] == "confirm")["pending_id"]
    await collect(assistant.confirm(session, pid, approve=False))
    assert fake_cal.bookings[b["uid"]]["status"] == "accepted"
    note = json.loads(llm.calls[1]["messages"][-1]["content"][0]["content"])
    assert note["executed"] is False and "declined" in note["note"]


async def test_failed_prepare_goes_straight_back_to_claude(make_assistant, fake_cal):
    fake_cal.add_booking(datetime(2026, 12, 17, 13, 0, tzinfo=LA))
    assistant, llm = make_assistant([
        make_message(("tool", "create_booking", {"event_type_id": 102, "start": "2026-12-17T13:00",
                                                 "attendee_name": "J", "attendee_email": "j@x.io"})),
        make_message(("text", "1 PM is taken — 1:30 works. Want that?")),
    ])
    session = await assistant.create_session()
    events = await collect(assistant.send(session, "book J at 1pm thursday"))
    assert "confirm" not in types(events)
    assert session.pending is None
    err = llm.calls[1]["messages"][-1]["content"][0]
    assert err["is_error"] is True and "nearby_open_times" in json.loads(err["content"])


async def test_parallel_reads_and_gated_action_in_one_turn(make_assistant, fake_cal):
    b = fake_cal.add_booking(datetime(2026, 12, 17, 15, 0, tzinfo=LA))
    assistant, llm = make_assistant([
        make_message(("tool", "list_bookings", {"show_to_user": False}),
                     ("tool", "cancel_booking", {"uid": b["uid"]})),
        make_message(("text", "Cancelled.")),
    ])
    session = await assistant.create_session()
    await collect(assistant.send(session, "cancel it"))
    await collect(assistant.confirm(session, session.pending.id, approve=True))
    results = llm.calls[1]["messages"][-1]["content"]
    assert [r["type"] for r in results] == ["tool_result", "tool_result"]
    ids = [blk.id for blk in session.messages[2]["content"] if blk.type == "tool_use"]
    assert [r["tool_use_id"] for r in results] == ids


async def test_confirmation_can_be_disabled(make_assistant, fake_cal):
    b = fake_cal.add_booking(datetime(2026, 12, 17, 15, 0, tzinfo=LA))
    assistant, _ = make_assistant([
        make_message(("tool", "cancel_booking", {"uid": b["uid"]})),
        make_message(("text", "Cancelled.")),
    ], require_confirmation=False)
    session = await assistant.create_session()
    events = await collect(assistant.send(session, "cancel my 3pm tomorrow"))
    assert "confirm" not in types(events) and "calendar_changed" in types(events)
    assert fake_cal.bookings[b["uid"]]["status"] == "cancelled"


async def test_refusal_keeps_history_valid(make_assistant):
    assistant, llm = make_assistant([
        make_message(("text", ""), stop_reason="refusal"),
        make_message(("text", "Hi again")),
    ])
    session = await assistant.create_session()
    events = await collect(assistant.send(session, "something"))
    assert "can't help" in "".join(e.get("text", "") for e in events)
    await collect(assistant.send(session, "hello"))
    roles = [m["role"] for m in llm.calls[1]["messages"]]
    assert roles == ["user", "system", "assistant", "user", "system"]


async def test_system_role_fallback(make_assistant):
    import anthropic
    import httpx2  # the SDK's HTTP layer

    req = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")
    err = anthropic.BadRequestError("role 'system' is not supported on this model",
                                    response=httpx2.Response(400, request=req), body=None)
    assistant, llm = make_assistant([err, make_message(("text", "ok"))])
    session = await assistant.create_session()
    events = await collect(assistant.send(session, "hello"))
    assert "error" not in types(events)
    folded = llm.calls[1]["messages"]
    assert [m["role"] for m in folded] == ["user"]
    assert folded[0]["content"][-1]["text"].startswith("<system-reminder>Current time:")


async def test_llm_error_is_reported_and_history_stays_usable(make_assistant):
    import anthropic

    assistant, llm = make_assistant([anthropic.APIConnectionError(request=None), make_message(("text", "back"))])
    session = await assistant.create_session()
    events = await collect(assistant.send(session, "hello"))
    assert events[-1]["type"] == "error" and "reach Claude" in events[-1]["message"]
    await collect(assistant.send(session, "hello again"))
    roles = [m["role"] for m in llm.calls[1]["messages"]]
    assert roles == ["user", "system", "assistant", "user", "system"]


async def test_cheaper_model_skips_fallbacks(make_assistant):
    assistant, llm = make_assistant([make_message(("text", "hi"))], model="claude-haiku-5-5")
    session = await assistant.create_session()
    await collect(assistant.send(session, "hello"))
    p = llm.calls[0]
    assert p["model"] == "claude-haiku-5-5" and "fallbacks" not in p and "betas" not in p


async def test_interrupted_tool_round_is_repaired(make_assistant):
    assistant, llm = make_assistant([make_message(("text", "ok"))])
    session = await assistant.create_session()
    dangling = make_message(("tool", "list_bookings", {"show_to_user": False}))
    session.messages += [{"role": "user", "content": [{"type": "text", "text": "hi"}]},
                         {"role": "assistant", "content": dangling.content}]
    await collect(assistant.send(session, "still there?"))
    sent = llm.calls[0]["messages"]
    assert sent[2]["content"][0]["type"] == "tool_result"
    assert sent[2]["content"][0]["tool_use_id"] == dangling.content[1].id


@pytest.mark.parametrize("text,expected", [
    ("yes", "approve"), ("Yes please!", "approve"), ("ok go ahead", "approve"), ("sounds good, thanks", "approve"),
    ("book it", "approve"), ("👍", "approve"), ("confirm", "approve"),
    ("no", "decline"), ("nope, thanks", "decline"), ("never mind", "decline"), ("don't", "decline"),
    ("hold on", "decline"),
    ("yes but at 4pm", "other"), ("make it 4pm", "other"), ("cancel", "other"), ("what about friday?", "other"),
    ("no, move it to 3", "other"), ("", "other"),
    ("好的", "approve"), ("确认！", "approve"), ("算了", "decline"), ("改到下午四点", "other"),
])
def test_classify_reply(text, expected):
    assert classify_reply(text) == expected

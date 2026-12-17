import json
from datetime import datetime

import httpx
from fakes import FIXED_NOW, LA, FakeCal, FakeLLM, make_message
from fastapi.testclient import TestClient

from calbot.agent import Assistant
from calbot.calcom import CalClient
from calbot.config import Settings
from calbot.server import create_app


def sse_events(resp) -> list[dict]:
    out = []
    for chunk in resp.text.split("\n\n"):
        for line in chunk.splitlines():
            if line.startswith("data: "):
                out.append(json.loads(line[6:]))
    return out


def build(script):
    settings = Settings(cal_api_key="cal_test_key")
    fake = FakeCal()
    cal = CalClient("cal_test_key", "https://api.cal.com/v2", http=httpx.AsyncClient(transport=fake.transport()))
    llm = FakeLLM(script)
    assistant = Assistant(settings, cal, llm=llm, clock=lambda: FIXED_NOW)
    return create_app(settings, assistant), fake, llm


def test_full_http_flow():
    app, fake, llm = build([
        make_message(("tool", "list_bookings", {"start_date": "2026-12-17", "end_date": "2026-12-17",
                                                "show_to_user": True})),
        make_message(("text", "You have one meeting tomorrow.")),
        make_message(("tool", "reschedule_booking", {"uid": "PLACEHOLDER", "new_start": "2026-12-17T16:00"})),
        make_message(("text", "Moved to 4:00 PM.")),
    ])
    b = fake.add_booking(datetime(2026, 12, 17, 10, 0, tzinfo=LA), attendee=("Sam", "sam@x.io"))
    llm.script[2].content[1].input["uid"] = b["uid"]

    with TestClient(app) as client:
        assert client.get("/").status_code == 200
        assert client.get("/static/app.js").status_code == 200
        health = client.get("/api/health").json()
        assert health["ok"] is True and health["require_confirmation"] is True

        s = client.post("/api/session", json={"timezone": "America/Los_Angeles"}).json()
        sid = s["session_id"]
        assert s["user"]["name"] == "Ada Founder" and s["timezone"] == "America/Los_Angeles"
        assert [e["id"] for e in s["event_types"]] == [101, 102, 103]

        agenda = client.get(f"/api/agenda?session_id={sid}").json()
        assert agenda["count"] == 1 and agenda["days"][0]["label"] == "Tomorrow"

        r = client.post("/api/chat", json={"session_id": sid, "message": "what's on tomorrow?"})
        assert r.headers["content-type"].startswith("text/event-stream")
        evs = sse_events(r)
        assert [e["type"] for e in evs] == ["tool_start", "tool_end", "card", "text", "text", "done"]
        assert evs[-1]["pending"] is False

        evs = sse_events(client.post("/api/chat", json={"session_id": sid, "message": "move it to 4pm",
                                                        "context": f"booking uid: {b['uid']}"}))
        confirm = next(e for e in evs if e["type"] == "confirm")
        assert evs[-1] == {"type": "done", "pending": True}
        assert llm.calls[2]["messages"][-2]["content"][0]["text"].endswith(f"[booking uid: {b['uid']}]")

        evs = sse_events(client.post("/api/confirm", json={"session_id": sid, "pending_id": confirm["pending_id"],
                                                           "approve": True}))
        kinds = [e["type"] for e in evs]
        assert "calendar_changed" in kinds and kinds[-1] == "done"
        assert fake.bookings[b["uid"]]["status"] == "cancelled"  # old one replaced by the rescheduled booking

        # stale confirmation id
        evs = sse_events(client.post("/api/confirm", json={"session_id": sid, "pending_id": "nope", "approve": True}))
        assert evs[0]["type"] == "error"

        assert client.post("/api/reset", json={"session_id": sid}).json() == {"ok": True}
        assert client.post("/api/chat", json={"session_id": "unknown", "message": "hi"}).status_code == 404


def test_setup_screen_when_unconfigured():
    app = create_app(Settings(cal_api_key=""))
    with TestClient(app) as client:
        health = client.get("/api/health").json()
        assert health["ok"] is False and "CAL_API_KEY" in health["config_error"]
        assert client.post("/api/session", json={}).status_code == 503

"""Web server: a JSON + Server-Sent-Events API and the single-page chat UI."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from collections.abc import AsyncIterator, Callable

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .agent import Assistant, ChatSession
from .calcom import CalAPIError, CalClient
from .config import ConfigError, Settings, load_settings
from .tools import shape_event_type

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"
SESSION_TTL_SECONDS = 12 * 3600


class SessionIn(BaseModel):
    timezone: str | None = None


class ResetIn(BaseModel):
    session_id: str


class ChatIn(BaseModel):
    session_id: str
    message: str = Field(min_length=1, max_length=4000)
    context: str | None = Field(default=None, max_length=500)


class ConfirmIn(BaseModel):
    session_id: str
    pending_id: str
    approve: bool


class AppState:
    def __init__(self, settings: Settings, assistant: Assistant | None, cal: CalClient | None,
                 config_error: str | None = None) -> None:
        self.settings = settings
        self.assistant = assistant
        self.cal = cal
        self.config_error = config_error
        self.sessions: dict[str, ChatSession] = {}
        self.tasks: set[asyncio.Task[Any]] = set()

    def gc(self) -> None:
        cutoff = time.time() - SESSION_TTL_SECONDS
        for sid in [sid for sid, s in self.sessions.items() if s.last_active < cutoff]:
            self.sessions.pop(sid, None)


def create_app(settings: Settings | None = None, assistant: Assistant | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        nonlocal settings, assistant
        config_error = None
        cal = None
        if settings is None:
            try:
                settings = load_settings()
            except ConfigError as exc:
                config_error = str(exc)
                settings = load_settings(require_cal_key=False)
        if assistant is None and not settings.cal_configured:
            config_error = config_error or (
                "CAL_API_KEY is not set. Create one in cal.com → Settings → Developer → API Keys, "
                "then put it in a .env file (see .env.example) and restart.")
        if assistant is None and settings.cal_configured:
            cal = CalClient(settings.cal_api_key, settings.cal_api_base)
            assistant = Assistant(settings, cal)
        elif assistant is not None:
            cal = assistant.cal
        app.state.calbot = AppState(settings, assistant, cal, config_error)
        yield
        if cal is not None:
            await cal.aclose()

    app = FastAPI(title="calbot", lifespan=lifespan)
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    def state() -> AppState:
        return app.state.calbot

    def get_session(session_id: str) -> ChatSession:
        s = state().sessions.get(session_id)
        if s is None:
            raise HTTPException(404, "session_expired")
        return s

    # ── Pages ────────────────────────────────────────────────────────────────

    @app.get("/", include_in_schema=False)
    async def index() -> HTMLResponse:
        # Cache-bust static assets with their modification time so a code change is never hidden
        # behind a stale browser cache.
        version = str(int(max(p.stat().st_mtime for p in STATIC_DIR.iterdir())))
        html = (STATIC_DIR / "index.html").read_text(encoding="utf-8").replace("__V__", version)
        return HTMLResponse(html, headers={"Cache-Control": "no-cache"})

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        st = state()
        return {
            "ok": st.assistant is not None,
            "config_error": st.config_error,
            "model": st.settings.model,
            "require_confirmation": st.settings.require_confirmation,
        }

    # ── Sessions ─────────────────────────────────────────────────────────────

    @app.post("/api/session")
    async def create_session(body: SessionIn) -> JSONResponse:
        st = state()
        if st.assistant is None:
            raise HTTPException(503, st.config_error or "Not configured")
        st.gc()
        try:
            session = await st.assistant.create_session(tz_hint=body.timezone)
        except CalAPIError as exc:
            return JSONResponse({"error": exc.message, "status": exc.status_code}, status_code=502)
        st.sessions[session.id] = session
        p = session.ctx.profile
        return JSONResponse({
            "session_id": session.id,
            "user": {"name": p.get("name"), "email": p.get("email"), "username": p.get("username"),
                     "avatar_url": p.get("avatarUrl")},
            "timezone": session.ctx.tz_name,
            "profile_timezone": p.get("timeZone"),
            "hour12": session.ctx.hour12,
            "event_types": [shape_event_type(et) for et in session.ctx.event_types],
            "require_confirmation": st.settings.require_confirmation,
        })

    @app.post("/api/reset")
    async def reset(body: ResetIn) -> dict[str, bool]:
        s = get_session(body.session_id)
        if s.lock.locked():
            raise HTTPException(409, "busy")
        state().assistant.reset(s)  # type: ignore[union-attr]
        return {"ok": True}

    # ── Chat (streams Server-Sent Events) ────────────────────────────────────



    def stream(session: ChatSession, make_events: Callable[[], AsyncIterator[dict[str, Any]]]) -> StreamingResponse:
        if session.lock.locked():
            raise HTTPException(409, "busy")
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

        # The turn runs as its own task: if the browser disconnects mid-turn, the turn still
        # finishes and the conversation history stays consistent.
        async def worker() -> None:
            try:
                async with session.lock:
                    async for ev in make_events():
                        await queue.put(ev)
            except Exception:
                log.exception("turn failed")
                await queue.put({"type": "error", "message": "Something went wrong on our side. Please try again."})
            finally:
                await queue.put({"type": "done", "pending": bool(session.pending)})

        task = asyncio.create_task(worker())
        state().tasks.add(task)
        task.add_done_callback(state().tasks.discard)

        async def sse() -> AsyncIterator[str]:
            while True:
                try:
                    ev = await asyncio.wait_for(queue.get(), timeout=15)
                except asyncio.TimeoutError:
                    yield ": keep-alive\n\n"
                    continue
                yield f"data: {json.dumps(ev, ensure_ascii=False)}\n\n"
                if ev.get("type") == "done":
                    return

        return StreamingResponse(sse(), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    @app.post("/api/chat")
    async def chat(body: ChatIn) -> StreamingResponse:
        s = get_session(body.session_id)
        assistant = state().assistant
        assert assistant is not None
        return stream(s, lambda: assistant.send(s, body.message, body.context))

    @app.post("/api/confirm")
    async def confirm(body: ConfirmIn) -> StreamingResponse:
        s = get_session(body.session_id)
        assistant = state().assistant
        assert assistant is not None
        return stream(s, lambda: assistant.confirm(s, body.pending_id, body.approve))

    # ── Sidebar agenda (direct API call, no LLM) ─────────────────────────────

    @app.get("/api/agenda")
    async def agenda(session_id: str, days: int = 7) -> JSONResponse:
        s = get_session(session_id)
        try:
            data = await s.executor.agenda(days=max(1, min(days, 14)))
        except CalAPIError as exc:
            return JSONResponse({"error": exc.message}, status_code=502)
        return JSONResponse(data)

    return app

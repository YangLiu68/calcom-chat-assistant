"""The conversation engine.

One `Assistant` serves many `ChatSession`s. A turn is an async generator of UI
events (dicts with a "type"), so the same engine drives the web UI and the CLI.

The tool loop is written by hand (rather than using the SDK tool runner)
because calendar-changing tools need a human-approval gate:

    user ─▶ Claude ─▶ read-only tools run immediately ─▶ Claude …
                   └▶ create / cancel / reschedule ─▶ prepared + previewed
                                                   ─▶ turn pauses: "confirm" event
    approve / decline / reply ─▶ tool_result(s) ─▶ Claude continues

History is append-only (full assistant `content`, thinking blocks included),
which keeps the prompt cache warm and preserved thinking valid.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from typing import Any
from collections.abc import AsyncIterator

import anthropic

from . import timeutil as tu
from .calcom import CalClient
from .config import Settings
from .prompts import build_system_prompt, turn_context
from .tools import (
    GATED_TOOLS,
    TOOL_DEFINITIONS,
    TOOL_STATUS_LABELS,
    PreparedAction,
    ToolContext,
    ToolExecutor,
    ToolOutcome,
    run_concurrently,
)

log = logging.getLogger(__name__)

MAX_TOOL_STEPS = 10
MAX_TOKENS = 64000
FALLBACK_BETA = "server-side-fallback-2026-07-01"
# Models that accept the server-side `fallbacks` parameter (others, e.g. Haiku, would reject it).
FALLBACK_MODELS = {"claude-fable-5-2", "claude-fable-5-1", "claude-mythos-5-2", "claude-mythos-5-1",
                   "claude-opus-5-5", "claude-opus-5", "claude-sonnet-5-5"}

Event = dict[str, Any]


# ─────────────────────────────────────────────────────────────────────────────
# Session state
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class PendingTurn:
    """A paused tool round: some calls already have results, some await approval."""

    tool_use_ids: list[str]
    results: dict[str, ToolOutcome]
    actions: list[PreparedAction]
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])

    def view(self) -> Event:
        return {"type": "confirm", "pending_id": self.id, "actions": [a.to_view() for a in self.actions]}


@dataclass
class ChatSession:
    id: str
    ctx: ToolContext
    executor: ToolExecutor
    system_prompt: str
    messages: list[dict[str, Any]] = field(default_factory=list)
    pending: PendingTurn | None = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    last_active: float = field(default_factory=time.time)

    def touch(self) -> None:
        self.last_active = time.time()


# ─────────────────────────────────────────────────────────────────────────────
# Interpreting a typed reply while a confirmation is pending
# ─────────────────────────────────────────────────────────────────────────────

_APPROVE_VOCAB = {
    "yes", "y", "yeah", "yea", "yep", "yup", "sure", "ok", "okay", "k", "kk", "confirm", "confirmed", "go",
    "ahead", "do", "it", "book", "send", "sounds", "looks", "good", "great", "perfect", "please", "pls",
    "thanks", "thank", "you", "correct", "approve", "approved", "that", "works", "lgtm", "ship", "fine",
    "alright", "absolutely", "definitely", "cool", "nice", "proceed", "👍",
}
_APPROVE_FILLER = {"please", "pls", "thanks", "thank", "you", "it", "that", "ahead"}
_DECLINE_VOCAB = {
    "no", "n", "nope", "nah", "don't", "dont", "do", "not", "stop", "never", "mind", "nevermind", "abort",
    "keep", "it", "thanks", "thank", "you", "please", "wait", "hold", "on", "now", "yet", "👎",
}
_DECLINE_FILLER = {"thanks", "thank", "you", "please", "it", "on", "now", "yet", "do", "mind"}


_APPROVE_PHRASES = {
    "好", "好的", "可以", "确认", "确定", "是", "是的", "行", "没问题", "对", "嗯", "好的谢谢", "可以的",
}
_DECLINE_PHRASES = {"不", "不要", "不用", "不用了", "算了", "先不要", "先别", "别", "等等", "等一下"}


def classify_reply(text: str) -> str:
    """'approve' | 'decline' | 'other' for a message typed while a confirmation card is open."""
    t = text.strip().lower().replace("’", "'")
    bare = re.sub(r"[\s!！。.,，~～]+", "", t)
    if bare in _APPROVE_PHRASES:
        return "approve"
    if bare in _DECLINE_PHRASES:
        return "decline"
    words = re.findall(r"[a-z']+|👍|👎", t)
    if not words or any(ch.isdigit() for ch in t):
        return "other"
    w = set(words)
    if w <= _APPROVE_VOCAB and w - _APPROVE_FILLER:
        return "approve"
    if w <= _DECLINE_VOCAB and w - _DECLINE_FILLER:
        return "decline"
    return "other"


# ─────────────────────────────────────────────────────────────────────────────
# The assistant
# ─────────────────────────────────────────────────────────────────────────────

class Assistant:
    def __init__(self, settings: Settings, cal: CalClient, llm: Any | None = None,
                 clock: Any | None = None) -> None:
        self.settings = settings
        self.cal = cal
        self.llm = llm or anthropic.AsyncAnthropic()
        self.clock = clock            # injectable "now" for tests
        self._system_role_ok = True   # mid-conversation system messages; auto-disabled if unsupported

    # Sessions ------------------------------------------------------------------

    async def create_session(self, tz_hint: str | None = None) -> ChatSession:
        profile, event_types = await asyncio.gather(self.cal.get_me(), self.cal.list_event_types())
        tz_name = next(
            (z for z in (self.settings.timezone, tz_hint, profile.get("timeZone")) if tu.is_valid_zone(z)),
            "UTC",
        )
        ctx = ToolContext(cal=self.cal, tz_name=tz_name, profile=profile, event_types=event_types, clock=self.clock)
        system_prompt = build_system_prompt(ctx, profile_tz=profile.get("timeZone"))
        return ChatSession(id=uuid.uuid4().hex, ctx=ctx, executor=ToolExecutor(ctx), system_prompt=system_prompt)

    # Public turn APIs ------------------------------------------------------------

    async def send(self, session: ChatSession, text: str, context: str | None = None) -> AsyncIterator[Event]:
        """Handle a typed user message. Yields UI events."""
        session.touch()
        text = (text or "").strip()
        if not text:
            return
        if session.pending:
            decision = classify_reply(text)
            if decision == "approve":
                async for ev in self._resolve(session, approve=True, user_text=None):
                    yield ev
            elif decision == "decline":
                async for ev in self._resolve(session, approve=False, user_text=None):
                    yield ev
            else:
                async for ev in self._resolve(session, approve=False, user_text=self._with_context(text, context)):
                    yield ev
            return

        self._repair_history(session)
        content: list[dict[str, Any]] = [{"type": "text", "text": self._with_context(text, context)}]
        session.messages.append({"role": "user", "content": content})
        session.messages.append({"role": "system", "content": turn_context(session.ctx)})
        async for ev in self._loop(session):
            yield ev

    async def confirm(self, session: ChatSession, pending_id: str, approve: bool) -> AsyncIterator[Event]:
        """Handle a click on a confirmation card."""
        session.touch()
        if not session.pending or session.pending.id != pending_id:
            yield {"type": "error", "message": "That request is no longer pending."}
            return
        async for ev in self._resolve(session, approve=approve, user_text=None):
            yield ev

    def reset(self, session: ChatSession) -> None:
        session.messages.clear()
        session.pending = None

    # Internals ---------------------------------------------------------------------

    @staticmethod
    def _with_context(text: str, context: str | None) -> str:
        if context:
            return f"{text}\n\n[{context.strip()}]"
        return text

    async def _resolve(self, session: ChatSession, *, approve: bool, user_text: str | None) -> AsyncIterator[Event]:
        pending = session.pending
        assert pending is not None
        session.pending = None
        results = dict(pending.results)
        yield {"type": "confirm_resolved", "pending_id": pending.id, "approved": approve}

        if approve:
            changed = False
            for action in pending.actions:
                label = {"Book": "Booking", "Reschedule": "Rescheduling", "Cancel": "Cancelling"}.get(
                    action.verb, action.verb)
                yield {"type": "tool_start", "id": action.tool_use_id, "name": action.tool, "label": label}
                try:
                    outcome = await session.executor.execute(action)
                except Exception as exc:  # defensive: always answer the tool call
                    log.exception("action %s crashed", action.tool)
                    outcome = ToolOutcome.error(f"Internal error: {exc.__class__.__name__}")
                results[action.tool_use_id] = outcome
                yield {"type": "tool_end", "id": action.tool_use_id, "name": action.tool, "ok": not outcome.is_error}
                if outcome.card:
                    yield {"type": "card", "card": outcome.card}
                changed = changed or outcome.calendar_changed
            if changed:
                yield {"type": "calendar_changed"}
        else:
            note = ("Not executed: instead of confirming, the user replied with the message below."
                    if user_text else "The user declined in the app. Nothing was changed.")
            for action in pending.actions:
                results[action.tool_use_id] = ToolOutcome.ok({"executed": False, "note": note})

        content = self._tool_results(pending.tool_use_ids, results)
        if user_text:
            content.append({"type": "text", "text": user_text})
        session.messages.append({"role": "user", "content": content})
        if user_text:
            session.messages.append({"role": "system", "content": turn_context(session.ctx)})
        async for ev in self._loop(session):
            yield ev

    @staticmethod
    def _tool_results(order: list[str], results: dict[str, ToolOutcome]) -> list[dict[str, Any]]:
        blocks = []
        for tid in order:
            out = results.get(tid) or ToolOutcome.error("No result (interrupted).")
            block: dict[str, Any] = {"type": "tool_result", "tool_use_id": tid, "content": out.content}
            if out.is_error:
                block["is_error"] = True
            blocks.append(block)
        return blocks

    async def _loop(self, session: ChatSession) -> AsyncIterator[Event]:
        for _ in range(MAX_TOOL_STEPS):
            holder: dict[str, Any] = {}
            async for ev in self._call_model(session, holder):
                yield ev
            response = holder.get("message")
            if response is None:
                self._close_dangling_turn(session)
                return

            tool_uses = [b for b in response.content if getattr(b, "type", None) == "tool_use"]
            stop = response.stop_reason

            if stop == "pause_turn":
                session.messages.append({"role": "assistant", "content": response.content})
                continue
            if stop == "refusal":
                self._append_text_only(session, response, "I can't help with that one.")
                yield {"type": "text", "text": "\n\nSorry — I can't help with that request."}
                return
            if stop == "max_tokens" and tool_uses:
                self._append_text_only(session, response, "(response cut off)")
                yield {"type": "error", "message": "The response was cut off. Please try again."}
                return

            session.messages.append({"role": "assistant", "content": response.content})
            if not tool_uses:
                return

            # ── Run the tool round ──────────────────────────────────────────
            read_calls = [(b.id, b.name, b.input) for b in tool_uses if b.name not in GATED_TOOLS]
            results: dict[str, ToolOutcome] = await run_concurrently(session.executor, read_calls) if read_calls else {}
            for tid, name, _ in read_calls:
                out = results[tid]
                yield {"type": "tool_end", "id": tid, "name": name, "ok": not out.is_error}
                if out.card:
                    yield {"type": "card", "card": out.card}

            actions: list[PreparedAction] = []
            for b in tool_uses:
                if b.name not in GATED_TOOLS:
                    continue
                try:
                    prepared = await session.executor.prepare(b.name, b.input, b.id)
                except Exception as exc:
                    log.exception("prepare %s crashed", b.name)
                    prepared = ToolOutcome.error(f"Internal error: {exc.__class__.__name__}")
                if isinstance(prepared, PreparedAction):
                    actions.append(prepared)
                    yield {"type": "tool_end", "id": b.id, "name": b.name, "ok": True}
                else:
                    results[b.id] = prepared
                    yield {"type": "tool_end", "id": b.id, "name": b.name, "ok": False}

            order = [b.id for b in tool_uses]
            if actions and self.settings.require_confirmation:
                session.pending = PendingTurn(tool_use_ids=order, results=results, actions=actions)
                yield session.pending.view()
                return

            changed = False
            for action in actions:
                try:
                    out = await session.executor.execute(action)
                except Exception as exc:  # defensive: always answer the tool call
                    log.exception("action %s crashed", action.tool)
                    out = ToolOutcome.error(f"Internal error: {exc.__class__.__name__}")
                results[action.tool_use_id] = out
                if out.card:
                    yield {"type": "card", "card": out.card}
                changed = changed or out.calendar_changed
            if changed:
                yield {"type": "calendar_changed"}
            session.messages.append({"role": "user", "content": self._tool_results(order, results)})

        yield {"type": "error", "message": "That took more steps than expected — please rephrase or try again."}

    # Model call ----------------------------------------------------------------------

    def _request_messages(self, session: ChatSession) -> list[dict[str, Any]]:
        msgs = list(session.messages)
        if not self._system_role_ok:
            msgs = _fold_system_messages(msgs)
        # Cache breakpoint on the last user-authored block: each request reuses the previous prefix.
        for i in range(len(msgs) - 1, -1, -1):
            m = msgs[i]
            if m["role"] == "user" and isinstance(m.get("content"), list) and m["content"]:
                last = dict(m["content"][-1])
                last["cache_control"] = {"type": "ephemeral"}
                msgs[i] = {**m, "content": [*m["content"][:-1], last]}
                break
        return msgs

    def _request_params(self, session: ChatSession) -> dict[str, Any]:
        params: dict[str, Any] = {
            "model": self.settings.model,
            "max_tokens": MAX_TOKENS,
            "system": [{"type": "text", "text": session.system_prompt, "cache_control": {"type": "ephemeral"}}],
            "tools": TOOL_DEFINITIONS,
            "messages": self._request_messages(session),
            "thinking": {"type": "adaptive"},
            "output_config": {"effort": self.settings.effort},
        }
        if self.settings.model in FALLBACK_MODELS:
            # If the model declines for policy reasons, let the API retry on its default fallback model.
            params["betas"] = [FALLBACK_BETA]
            params["fallbacks"] = "default"
        return params

    async def _call_model(self, session: ChatSession, holder: dict[str, Any]) -> AsyncIterator[Event]:
        for attempt in range(2):
            started = time.perf_counter()
            try:
                async with self.llm.beta.messages.stream(**self._request_params(session)) as stream:
                    async for event in stream:
                        etype = getattr(event, "type", None)
                        if etype == "text":
                            yield {"type": "text", "text": event.text}
                        elif etype == "content_block_start":
                            block = event.content_block
                            if getattr(block, "type", None) == "tool_use":
                                yield {"type": "tool_start", "id": block.id, "name": block.name,
                                       "label": TOOL_STATUS_LABELS.get(block.name, "Working")}
                    message = await stream.get_final_message()
                holder["message"] = message
                u = getattr(message, "usage", None)
                if u is not None:
                    log.info("claude %s stop=%s in=%s out=%s cache_read=%s cache_write=%s %.1fs",
                             getattr(message, "model", "?"), message.stop_reason,
                             getattr(u, "input_tokens", "?"), getattr(u, "output_tokens", "?"),
                             getattr(u, "cache_read_input_tokens", "?"),
                             getattr(u, "cache_creation_input_tokens", "?"), time.perf_counter() - started)
                return
            except anthropic.BadRequestError as exc:
                msg = str(exc).lower()
                if self._system_role_ok and "system" in msg and "role" in msg and attempt == 0:
                    log.warning("Model rejected mid-conversation system messages; folding them into user turns.")
                    self._system_role_ok = False
                    continue
                log.error("Claude rejected the request: %s", exc)
                yield {"type": "error", "message": f"Claude rejected the request: {_short(exc)}"}
                return
            except anthropic.AuthenticationError:
                yield {"type": "error", "message": "Claude credentials are missing or invalid. Run `ant auth login` "
                                                   "or set ANTHROPIC_API_KEY, then restart."}
                return
            except anthropic.PermissionDeniedError as exc:
                yield {"type": "error", "message": f"This Claude key can't use that model: {_short(exc)}"}
                return
            except anthropic.RateLimitError:
                yield {"type": "error", "message": "Claude is rate-limited right now. Try again in a moment."}
                return
            except anthropic.APIStatusError as exc:
                log.error("Claude API error: %s", exc)
                yield {"type": "error", "message": f"Claude API error ({exc.status_code}). Please try again."}
                return
            except anthropic.APIConnectionError:
                yield {"type": "error", "message": "Couldn't reach Claude. Check your internet connection."}
                return
            except Exception as exc:  # e.g. no credentials configured at all
                log.exception("Unexpected error calling Claude")
                msg = str(exc)
                if "auth" in msg.lower() or "api_key" in msg.lower() or "credential" in msg.lower():
                    msg = ("No Claude credentials found. Run `ant auth login` or set ANTHROPIC_API_KEY, "
                           "then restart.")
                yield {"type": "error", "message": msg or exc.__class__.__name__}
                return

    # History hygiene -------------------------------------------------------------------

    @staticmethod
    def _append_text_only(session: ChatSession, response: Any, fallback: str) -> None:
        texts = [{"type": "text", "text": b.text} for b in response.content
                 if getattr(b, "type", None) == "text" and getattr(b, "text", "")]
        session.messages.append({"role": "assistant", "content": texts or [{"type": "text", "text": fallback}]})

    @staticmethod
    def _repair_history(session: ChatSession) -> None:
        """If a turn was interrupted after Claude asked for tools, answer those calls so the API accepts
        the next request (every tool_use needs a tool_result in the following user message)."""
        last = next((m for m in reversed(session.messages) if m["role"] != "system"), None)
        if not last or last["role"] != "assistant":
            return
        ids = [b.id for b in last["content"] if getattr(b, "type", None) == "tool_use"]
        if ids:
            session.messages.append({"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": tid, "is_error": True,
                 "content": "Interrupted before this ran; nothing was changed."} for tid in ids]})

    @staticmethod
    def _close_dangling_turn(session: ChatSession) -> None:
        """After a failed model call, leave history in a state the next request accepts."""
        # Drop trailing system notes and, if the conversation now ends on a plain user message that never
        # got an answer, keep it but add a short assistant acknowledgement so roles keep alternating.
        if session.messages and session.messages[-1]["role"] in ("user", "system"):
            session.messages.append({"role": "assistant",
                                     "content": [{"type": "text", "text": "(No response — an error occurred.)"}]})


def _short(exc: Exception) -> str:
    msg = getattr(exc, "message", None) or str(exc)
    return msg if len(msg) < 300 else msg[:300] + "…"


def _fold_system_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """For models without mid-conversation system messages: move them into the preceding user turn."""
    out: list[dict[str, Any]] = []
    for m in messages:
        if m["role"] == "system":
            note = {"type": "text", "text": f"<system-reminder>{m['content']}</system-reminder>"}
            if out and out[-1]["role"] == "user":
                prev = out[-1]
                content = prev["content"] if isinstance(prev["content"], list) else [
                    {"type": "text", "text": prev["content"]}]
                out[-1] = {**prev, "content": [*content, note]}
            else:
                out.append({"role": "user", "content": [note]})
            continue
        out.append(m)
    return out

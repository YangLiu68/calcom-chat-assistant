"""Terminal chat: `python -m calbot.cli` (or `calbot-cli`)."""

from __future__ import annotations

import asyncio
import logging
import sys
from typing import Any
from collections.abc import AsyncIterator

from rich.console import Console
from rich.live import Live
from rich.markdown import Markdown
from rich.panel import Panel
from rich.table import Table

from . import timeutil as tu
from .agent import Assistant, ChatSession
from .calcom import CalAPIError, CalClient
from .config import ConfigError, load_settings

HELP = "Commands: /agenda (next 7 days) · /new (fresh conversation) · /quit"
EXAMPLES = [
    "what's on my calendar tomorrow?",
    "book a 30-min intro with a candidate Thursday afternoon",
    "move my 3pm to later today",
    "cancel my next meeting",
]


class Renderer:
    def __init__(self, console: Console) -> None:
        self.console = console
        self.buf = ""
        self.live: Live | None = None

    def _flush(self) -> None:
        if self.live:
            self.live.stop()
            self.live = None
        self.buf = ""

    def handle(self, ev: dict[str, Any]) -> None:
        t = ev.get("type")
        if t == "text":
            if self.live is None:
                self.live = Live(Markdown(""), console=self.console, refresh_per_second=15)
                self.live.start()
            self.buf += ev["text"]
            self.live.update(Markdown(self.buf.strip() or " "))
        elif t == "tool_start":
            self._flush()
            self.console.print(f"  [dim]· {ev.get('label', 'Working')}…[/]")
        elif t == "card":
            self._flush()
            render_card(self.console, ev["card"])
        elif t == "confirm":
            self._flush()
            for a in ev["actions"]:
                body = "\n".join(a["lines"])
                style = "red" if a.get("danger") else "cyan"
                self.console.print(Panel(body, title=f"[bold]{a['verb']}[/] · {a['title']}", border_style=style,
                                         expand=False))
        elif t == "error":
            self._flush()
            self.console.print(f"[red]✗ {ev['message']}[/]")
        elif t in ("done",):
            self._flush()

    def finish(self) -> None:
        self._flush()


def render_card(console: Console, card: dict[str, Any]) -> None:
    kind = card.get("kind")
    if kind == "bookings":
        items = card.get("items") or []
        if not items:
            console.print(f"  [dim]{card.get('title')}: nothing scheduled.[/]")
            return
        table = Table(title=card.get("title"), title_justify="left", show_edge=False, header_style="bold dim")
        table.add_column("Day")
        table.add_column("Time")
        table.add_column("Meeting")
        table.add_column("With")
        for it in items:
            style = "dim" if it.get("is_past") else ""
            status = "" if it.get("status") in (None, "accepted") else f" [yellow]({it['status']})[/]"
            table.add_row(it["day_label"], it["time_label"], it["title"] + status, ", ".join(it.get("people") or []),
                          style=style)
        console.print(table)
    elif kind == "slots":
        console.print(f"  [bold]{card.get('title')}[/]")
        for d in card.get("days") or []:
            times = " · ".join(s["label"] for s in d["slots"][:12])
            more = f" (+{len(d['slots']) - 12} more)" if len(d["slots"]) > 12 else ""
            console.print(f"    {d['label']:<12} {times}{more}")
        if card.get("empty"):
            console.print("    [dim]No openings found.[/]")
    elif kind == "result":
        status = card.get("status")
        mark = {"booked": "[green]✓[/]", "rescheduled": "[green]✓[/]", "cancelled": "[yellow]✓[/]",
                "pending": "[yellow]…[/]"}.get(status, "[red]✗[/]")
        lines = " — ".join(x for x in card.get("lines", []) if x)
        url = f"\n    {card['url']}" if card.get("url") else ""
        console.print(f"  {mark} [bold]{card.get('title')}[/]  {lines}{url}")


async def _consume(renderer: Renderer, events: AsyncIterator[dict[str, Any]]) -> None:
    try:
        async for ev in events:
            renderer.handle(ev)
    finally:
        renderer.finish()


async def _ask(console: Console, prompt: str) -> str:
    return (await asyncio.to_thread(console.input, prompt)).strip()


async def run() -> int:
    logging.basicConfig(level=logging.WARNING)
    console = Console()
    try:
        settings = load_settings()
    except ConfigError as exc:
        console.print(f"[red]{exc}[/]")
        return 1

    cal = CalClient(settings.cal_api_key, settings.cal_api_base)
    assistant = Assistant(settings, cal)
    try:
        with console.status("Connecting to cal.com…"):
            session: ChatSession = await assistant.create_session(tz_hint=tu.detect_local_zone())
    except CalAPIError as exc:
        console.print(f"[red]Couldn't connect to cal.com: {exc.message}[/]")
        await cal.aclose()
        return 1

    name = (session.ctx.profile.get("name") or "there").split(" ")[0]
    console.print(Panel.fit(
        f"[bold]Hi {name}![/] I can book, show, move and cancel your cal.com meetings.\n"
        f"[dim]Time zone: {session.ctx.tz_name} · {len(session.ctx.event_types)} event types · {HELP}[/]\n\n"
        + "\n".join(f"  [cyan]›[/] {e}" for e in EXAMPLES),
        border_style="dim",
    ))
    renderer = Renderer(console)
    try:
        while True:
            try:
                text = await _ask(console, "\n[bold]you ›[/] ")
            except (EOFError, KeyboardInterrupt):
                break
            if not text:
                continue
            if text in ("/quit", "/exit", "exit", "quit"):
                break
            if text == "/new":
                assistant.reset(session)
                console.print("[dim]Started a fresh conversation.[/]")
                continue
            if text == "/agenda":
                data = await session.executor.agenda(7)
                items = [it for d in data["days"] for it in d["items"]]
                render_card(console, {"kind": "bookings", "title": "Next 7 days", "items": items})
                continue

            console.print()
            await _consume(renderer, assistant.send(session, text))
            # A calendar change is waiting for approval.
            while session.pending:
                answer = await _ask(console, "[bold]Confirm?[/] [dim](y = yes, n = no, or type a change)[/] ")
                pending_id = session.pending.id
                low = answer.lower()
                if low in ("y", "yes"):
                    await _consume(renderer, assistant.confirm(session, pending_id, True))
                elif low in ("", "n", "no"):
                    await _consume(renderer, assistant.confirm(session, pending_id, False))
                else:
                    await _consume(renderer, assistant.send(session, answer))
    finally:
        await cal.aclose()
    console.print("[dim]Bye![/]")
    return 0


def main() -> None:
    sys.exit(asyncio.run(run()))


if __name__ == "__main__":
    main()

"""`python -m calbot` — start the web app (use `python -m calbot.cli` for the terminal)."""

from __future__ import annotations

import argparse
import logging
import threading
import webbrowser

import uvicorn

from .config import ConfigError, load_settings


def main() -> None:
    parser = argparse.ArgumentParser(description="Chat with your cal.com calendar in the browser.")
    parser.add_argument("--host", help="interface to bind (default 127.0.0.1)")
    parser.add_argument("--port", type=int, help="port (default 8000)")
    parser.add_argument("--no-browser", action="store_true", help="don't open a browser tab")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        settings = load_settings()
    except ConfigError as exc:
        print(f"\n⚠️  {exc}\n   The app will start and show setup instructions.\n")
        settings = load_settings(require_cal_key=False)

    host = args.host or settings.host
    port = args.port or settings.port
    url = f"http://{'localhost' if host in ('127.0.0.1', '0.0.0.0') else host}:{port}"
    print(f"\n  calbot is running → {url}\n  model: {settings.model} · effort: {settings.effort}\n")
    if not args.no_browser:
        threading.Timer(1.2, lambda: webbrowser.open(url)).start()

    from .server import create_app

    uvicorn.run(create_app(settings), host=host, port=port, log_level="warning")


if __name__ == "__main__":
    main()

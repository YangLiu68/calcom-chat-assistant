"""Runtime settings, read from environment variables (and a local .env file)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

DEFAULT_MODEL = "claude-opus-5-5"
DEFAULT_CAL_API_BASE = "https://api.cal.com/v2"
_EFFORTS = {"low", "medium", "high", "xhigh", "max"}


class ConfigError(RuntimeError):
    """Raised when required configuration is missing or invalid."""


def _flag(value: str | None, default: bool) -> bool:
    if value is None or value.strip() == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    cal_api_key: str
    cal_api_base: str = DEFAULT_CAL_API_BASE
    model: str = DEFAULT_MODEL
    effort: str = "medium"
    timezone: str | None = None
    require_confirmation: bool = True
    host: str = "127.0.0.1"
    port: int = 8000

    @property
    def cal_configured(self) -> bool:
        return bool(self.cal_api_key)


def load_settings(env_file: str | Path | None = None, *, require_cal_key: bool = True) -> Settings:
    """Load settings from the environment.

    A `.env` file in the current directory (or `env_file`) is read first; real
    environment variables win over values in the file.
    """
    load_dotenv(env_file or Path.cwd() / ".env", override=False)

    cal_key = os.getenv("CAL_API_KEY", "").strip()
    if require_cal_key and not cal_key:
        raise ConfigError(
            "CAL_API_KEY is not set. Create one in cal.com → Settings → Developer → API Keys, "
            "then put it in a .env file (see .env.example)."
        )

    effort = os.getenv("CALBOT_EFFORT", "medium").strip().lower()
    if effort not in _EFFORTS:
        raise ConfigError(f"CALBOT_EFFORT must be one of {sorted(_EFFORTS)}, got {effort!r}")

    port_raw = os.getenv("CALBOT_PORT", "8000").strip()
    try:
        port = int(port_raw)
    except ValueError as exc:  # pragma: no cover - trivial
        raise ConfigError(f"CALBOT_PORT must be an integer, got {port_raw!r}") from exc

    return Settings(
        cal_api_key=cal_key,
        cal_api_base=os.getenv("CAL_API_BASE", DEFAULT_CAL_API_BASE).strip().rstrip("/"),
        model=os.getenv("CALBOT_MODEL", DEFAULT_MODEL).strip() or DEFAULT_MODEL,
        effort=effort,
        timezone=(os.getenv("CALBOT_TIMEZONE") or "").strip() or None,
        require_confirmation=_flag(os.getenv("CALBOT_REQUIRE_CONFIRMATION"), True),
        host=os.getenv("CALBOT_HOST", "127.0.0.1").strip(),
        port=port,
    )

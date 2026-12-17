from __future__ import annotations

import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from calbot.calcom import CalClient  # noqa: E402
from calbot.config import Settings  # noqa: E402
from calbot.tools import ToolContext, ToolExecutor  # noqa: E402
from fakes import EVENT_TYPES, FIXED_NOW, ME, USER_TZ, FakeCal  # noqa: E402


@pytest.fixture
def fake_cal() -> FakeCal:
    return FakeCal()


@pytest.fixture
async def cal_client(fake_cal: FakeCal):
    http = httpx.AsyncClient(transport=fake_cal.transport())
    client = CalClient("cal_test_key", "https://api.cal.com/v2", http=http)
    yield client
    await http.aclose()


@pytest.fixture
def ctx(cal_client: CalClient) -> ToolContext:
    return ToolContext(cal=cal_client, tz_name=USER_TZ, profile=dict(ME), event_types=list(EVENT_TYPES),
                       clock=lambda: FIXED_NOW)


@pytest.fixture
def executor(ctx: ToolContext) -> ToolExecutor:
    return ToolExecutor(ctx)


@pytest.fixture
def settings() -> Settings:
    return Settings(cal_api_key="cal_test_key")

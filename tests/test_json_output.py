"""Tests for the --json output structure."""

from datetime import datetime, timedelta, timezone

import pytest

from ccburn.app import CCBurnApp
from ccburn.data.models import LimitType, UsageSnapshot
from ccburn.display import gauges


@pytest.fixture
def emoji_terminal(monkeypatch):
    """Pretend the terminal can show emoji, so icons don't fall back to ASCII."""
    monkeypatch.setattr(gauges, "_emoji_support_cache", True)


def _app_with(session_pct: float, weekly_pct: float) -> CCBurnApp:
    """An app whose last snapshot is 30 min into the session and 1 day into the week."""
    now = datetime.now(timezone.utc)
    snapshot = UsageSnapshot.from_api_response(
        {
            "five_hour": {
                "utilization": session_pct,
                "resets_at": (now + timedelta(hours=4.5)).isoformat(),
            },
            "seven_day": {
                "utilization": weekly_pct,
                "resets_at": (now + timedelta(days=6)).isoformat(),
            },
        },
        timestamp=now,
    )
    app = CCBurnApp(limit_type=LimitType.SESSION, json_output=True)
    app.last_snapshot = snapshot
    app.snapshots = [snapshot]
    return app


class TestJsonIcon:
    """Each limit in --json carries the same pace icon the TUI and --compact show."""

    def test_ahead_of_pace_gets_the_alarm(self, emoji_terminal):
        # 62% used 10% of the way through the session
        limits = _app_with(62, 5)._create_json_output()["limits"]
        assert limits["session"]["icon"] == "🚨"

    def test_behind_pace_gets_the_ice(self, emoji_terminal):
        # 5% used a seventh of the way through the week
        limits = _app_with(62, 5)._create_json_output()["limits"]
        assert limits["weekly"]["icon"] == "🧊"

    def test_ascii_terminal_gets_the_ascii_icon(self, monkeypatch):
        monkeypatch.setattr(gauges, "_emoji_support_cache", False)
        limits = _app_with(62, 5)._create_json_output()["limits"]
        assert limits["session"]["icon"] == "[!]"

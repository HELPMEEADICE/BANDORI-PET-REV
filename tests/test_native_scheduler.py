"""Exercise scheduling through the application boundary."""
from datetime import datetime, timedelta, timezone

import pytest

from bandori_core import reminder_core as core


@pytest.mark.parametrize("tz", [None, timezone(timedelta(hours=8))])
def test_alarm_calendar_and_wall_clock(tz):
    monday = datetime(2024, 2, 26, 9, 30, 55, tzinfo=tz)
    for day in range(7):
        now = monday + timedelta(days=day)
        minute = now.replace(second=0)
        assert core.compute_next_alarm_at("09:30", [day], now) == minute + timedelta(days=7)
        assert core.compute_next_alarm_at("09:31", "每天", now) == minute + timedelta(minutes=1)
        assert core.compute_next_alarm_at("09:29", [], now) == minute + timedelta(days=1, minutes=-1)
    assert core.compute_next_alarm_at("09:30", [], monday, "2024-02-29") == datetime(2024, 2, 29, 9, 30, tzinfo=tz)
    assert core.compute_next_alarm_at("09:30", [], monday, "2024-02-30") is None


@pytest.mark.parametrize("tz", [None, timezone.utc])
def test_overnight_window_includes_last_minute(tz):
    item = {"schedule_type": "interval", "active_start": "22:00", "active_end": "08:00", "interval_minutes": 30}
    now = datetime(2024, 2, 29, 7, 30, 59, tzinfo=tz)
    assert core.compute_next_proactive_at(item, now) == now + timedelta(minutes=30)
    assert core.compute_next_proactive_at(item, now + timedelta(seconds=1)) == now.replace(hour=22, minute=0, second=0)


def test_pomodoro_finishes_after_final_break():
    assert core.advance_pomodoro_phase("focus", 3, 4) == ("long_break", 4)
    assert core.advance_pomodoro_phase("long_break", 4, 4) == ("completed", 4)
    assert core.advance_pomodoro_phase("short_break", 1, 4) == ("focus", 1)

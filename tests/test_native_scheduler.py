"""Compare native scheduling decisions with the source-checkout fallback."""
from datetime import datetime, timedelta
from unittest.mock import patch

import pytest

from bandori_core import reminder_core as core


def decisions():
    monday = datetime(2024, 2, 26, 9, 30, 55)
    for day in range(7):
        now = monday + timedelta(days=day)
        for days in ([], [day], [0, 4, 6], "工作日", "每天"):
            for time in ("09:29", "09:30", "09:31"):
                yield core.compute_next_alarm_at(time, days, now)
        for date in ("2024-02-29", "2024-03-01", "2024-02-30"):
            yield core.compute_next_alarm_at("09:30", [], now, date)
    for start, end in (("22:00", "08:00"), ("09:00", "09:00"), ("09:00", "22:00")):
        for minute in range(0, 1440, 10):
            yield core.compute_next_proactive_at({
                "schedule_type": "interval", "active_start": start, "active_end": end,
                "interval_minutes": 30,
            }, monday + timedelta(minutes=minute))
    for repeats in (1, 4, 24):
        for phase in ("focus", "short_break", "long_break"):
            for completed in range(repeats + 1):
                yield core.advance_pomodoro_phase(phase, completed, repeats)


def test_native_scheduler_matches_python():
    if core._scheduler is None:
        pytest.skip("Build tools/build_scheduler.py before testing the native scheduler")
    actual = list(decisions())
    with patch.object(core, "_scheduler", None):
        assert actual == list(decisions())

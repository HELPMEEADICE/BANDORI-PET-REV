from datetime import datetime
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from bandori_core.alarm_manager import ReminderScheduler


class ReminderSchedulerTest(unittest.TestCase):
    def test_missing_native_audio_keeps_reminders_running(self):
        with (
            patch.dict("sys.modules", {"bandori_core._pet_audio": None}),
            patch("bandori_core.alarm_manager.DatabaseManager"),
            patch("bandori_core.alarm_manager.QTimer") as timer,
            patch.object(ReminderScheduler, "reload"),
            patch("bandori_core.alarm_manager.TTSRequestWorker") as worker,
            self.assertLogs("bandori_core.alarm_manager", level="WARNING") as logs,
        ):
            scheduler = ReminderScheduler({"tts_enabled": True}, Mock(), Mock(), Mock())
            timer.return_value.start.assert_called_once()
            self.assertIn("tools/build_audio.py", logs.output[0])
            self.assertFalse(scheduler._tts_enabled())
            scheduler._speak_tts_text("Reminder", "test")
            worker.assert_not_called()

    def test_stopped_scheduler_ignores_late_tick(self):
        scheduler = SimpleNamespace(
            _stopped=True,
            _cfg=Mock(),
        )

        ReminderScheduler._tick(scheduler)

        scheduler._cfg.get.assert_not_called()

    def test_network_worker_cancellation_uses_worker_cancel(self):
        worker = Mock()
        worker.isRunning.return_value = True

        ReminderScheduler._cancel_worker(worker)

        worker.cancel.assert_called_once()
        worker.requestInterruption.assert_not_called()
        worker.wait.assert_called_once_with(250)

    def test_persist_config_reports_false_result_once(self):
        scheduler = SimpleNamespace(
            _cfg=SimpleNamespace(save=Mock(return_value=False)),
            _persist_failure_reported=False,
            _report_persist_failure=Mock(),
        )

        self.assertFalse(ReminderScheduler._persist_config(scheduler, "tick"))
        self.assertFalse(ReminderScheduler._persist_config(scheduler, "tick"))

        scheduler._report_persist_failure.assert_called_once_with("tick")

    def test_persist_config_accepts_successful_save(self):
        scheduler = SimpleNamespace(
            _cfg=SimpleNamespace(save=Mock(return_value=True)),
            _persist_failure_reported=True,
            _report_persist_failure=Mock(),
        )

        self.assertTrue(ReminderScheduler._persist_config(scheduler, "tick"))
        self.assertFalse(scheduler._persist_failure_reported)
        scheduler._report_persist_failure.assert_not_called()

    def test_pending_reminders_fill_available_generation_slots(self):
        scheduler = SimpleNamespace(
            _stopped=False,
            _pending_contexts=[{"id": index} for index in range(6)],
            _active_generations={},
            _max_concurrent_generations=4,
            _start_generation_context=Mock(),
        )
        scheduler._start_generation_context.side_effect = (
            lambda context: scheduler._active_generations.__setitem__(context["id"], context)
        )

        ReminderScheduler._drain_pending_contexts(scheduler)

        self.assertEqual(4, scheduler._start_generation_context.call_count)
        self.assertEqual([{"id": 4}, {"id": 5}], scheduler._pending_contexts)

    def test_running_cancelled_worker_is_retained_until_it_stops(self):
        worker = Mock()
        worker.isRunning.return_value = True
        scheduler = SimpleNamespace(_workers=[worker], _ignored_workers={worker})

        with patch("bandori_core.alarm_manager.QTimer.singleShot") as single_shot:
            ReminderScheduler._forget_worker(scheduler, worker)

        self.assertEqual([worker], scheduler._workers)
        worker.deleteLater.assert_not_called()
        single_shot.assert_called_once()

    def test_running_worker_delays_scheduler_shutdown(self):
        worker = Mock()
        worker.isRunning.return_value = True
        scheduler = SimpleNamespace(
            _workers=[worker],
            _cancelled_tts_workers=[],
            _screen_awareness_worker=None,
            _tts_worker=None,
        )

        self.assertTrue(ReminderScheduler.has_running_workers(scheduler))


    def test_regular_reminder_does_not_use_screen_awareness_display_mode(self):
        from bandori_ui.tray_utils import tray_can_notify
        from bandori_platform.macos_status_item import MacOSStatusItem
        tray = MacOSStatusItem.__new__(MacOSStatusItem)
        self.assertFalse(tray_can_notify(tray))
        scheduler = SimpleNamespace(
            _cfg=SimpleNamespace(get=lambda key, default=None: {
                "reminder_display_mode": "system",
                "screen_awareness_display_mode": "floating",
            }.get(key, default)),
            _display_name=Mock(return_value="角色"),
            _system_notify=Mock(side_effect=lambda *_: tray_can_notify(tray)),
            _broadcast_event=Mock(),
            _speak_tts_text=Mock(),
        )

        ReminderScheduler._show_reminder(
            scheduler,
            {"kind": "alarm", "title": "闹钟", "character": "角色"},
            "测试提醒",
            "surprised",
        )

        scheduler._system_notify.assert_called_once_with("闹钟", "角色", "测试提醒")
        scheduler._speak_tts_text.assert_called_once_with("测试提醒", "角色")
        scheduler._broadcast_event.assert_not_called()


    def test_defer_overdue_proactive_items_on_startup(self):
        now = datetime(2026, 6, 8, 20, 0, 0)
        proactive = {
            "enabled": True,
            "items": [
                {
                    "id": "water",
                    "enabled": True,
                    "schedule_type": "interval",
                    "interval_minutes": 90,
                    "active_start": "09:00",
                    "active_end": "22:00",
                    "next_at": "2026-06-08T19:30:00",
                },
                {
                    "id": "evening_review",
                    "enabled": True,
                    "schedule_type": "daily",
                    "time": "21:30",
                    "next_at": "2026-06-08T21:30:00",
                },
            ],
        }

        ReminderScheduler._defer_overdue_proactive_items(None, proactive, now)

        self.assertEqual("2026-06-08T21:30:00", proactive["items"][0]["next_at"])
        self.assertEqual("2026-06-08T21:30:00", proactive["items"][1]["next_at"])

    def test_proactive_policy_skip_does_not_generate_text(self):
        scheduler = SimpleNamespace(
            _cfg=SimpleNamespace(),
            _reminder_character=Mock(return_value="kasumi"),
            _start_text_generation=Mock(),
            _current_desktop_state=Mock(return_value={"state": "gaming"}),
            _care_policy_decision=Mock(return_value={
                "allow": False,
                "reason": "gaming_silent",
                "next_delay_minutes": 60,
            }),
            _record_care_policy_skip=Mock(),
        )

        result = ReminderScheduler._trigger_proactive_item(
            scheduler,
            {"id": "water", "kind": "water", "title": "water", "description": "", "schedule_type": "interval"},
            {"character": "kasumi"},
            datetime(2026, 6, 9, 12, 0, 0),
        )

        self.assertFalse(result["triggered"])
        scheduler._start_text_generation.assert_not_called()
        scheduler._record_care_policy_skip.assert_called_once()



if __name__ == "__main__":
    unittest.main()

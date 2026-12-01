import sys
import tempfile
import types
import unittest
from datetime import datetime, timedelta
from pathlib import Path

try:
    import telegram  # noqa: F401
except ModuleNotFoundError:
    telegram_module = types.ModuleType("telegram")
    telegram_module.Update = object
    telegram_ext_module = types.ModuleType("telegram.ext")
    telegram_ext_module.Application = object
    telegram_ext_module.CommandHandler = object
    telegram_ext_module.ContextTypes = types.SimpleNamespace(DEFAULT_TYPE=object)
    sys.modules["telegram"] = telegram_module
    sys.modules["telegram.ext"] = telegram_ext_module

import bypass
from bypass import BypassTracker
from monitor import update_bypass
from settings import SettingsStore

T0 = datetime(2026, 12, 1, 14, 0, 0)


def reading(status: str, load: str = "40", voltage: str = "230") -> dict[str, str]:
    return {
        "ups.status": status,
        "ups.load": load,
        "input.voltage": voltage,
        "battery.charge": "100",
    }


class FakeBot:
    def __init__(self, reminder_seconds: float = 600) -> None:
        self.config = types.SimpleNamespace(ups_watts=2700)
        self.bypass_reminder_seconds = reminder_seconds
        self.bypass_tracker = None


class BypassTrackerTests(unittest.TestCase):
    def test_summary_has_duration_peak_average_and_overload_time(self) -> None:
        tracker = BypassTracker(0, T0, reading("OL BYPASS", "50", "228"))
        tracker.sample(10, T0 + timedelta(seconds=10), reading("OL BYPASS OVER", "120", "235"))
        tracker.sample(40, T0 + timedelta(seconds=40), reading("OL BYPASS", "50", "231"))
        summary = tracker.finish(60, T0 + timedelta(seconds=60))

        self.assertEqual(summary.duration_seconds, 60)
        self.assertEqual(summary.peak_load_percent, 120)
        # 50% for 10 s, 120% for 30 s, 50% for 20 s
        self.assertAlmostEqual(summary.average_load_percent, (500 + 3600 + 1000) / 60)
        self.assertEqual(summary.overload_seconds, 30)
        self.assertEqual(summary.first_overload_at, T0 + timedelta(seconds=10))
        self.assertEqual(summary.min_input_voltage, 228)
        self.assertEqual(summary.max_input_voltage, 235)

        text = bypass.left_message(summary, reading("OL"), 2700)
        self.assertIn("Bypass duration:</b> 1m 0s", text)
        self.assertIn("120% (~3240 W), 20% / ~540 W over rating", text)
        self.assertIn("Overload time:</b> 0m 30s", text)
        self.assertIn("Overload ended:</b> 2026-12-01 14:00:40", text)
        self.assertIn("228–235 V", text)

    def test_no_overload_is_reported_plainly(self) -> None:
        tracker = BypassTracker(0, T0, reading("OL BYPASS"))
        text = bypass.left_message(tracker.finish(5, T0), reading("OL"), 2700)
        self.assertIn("none reported during bypass", text)

    def test_reminders_follow_interval_and_can_be_off(self) -> None:
        tracker = BypassTracker(0, T0, reading("OL BYPASS"))
        self.assertFalse(tracker.reminder_due(299, 300))
        self.assertTrue(tracker.reminder_due(300, 300))
        tracker.mark_reminded(300)
        self.assertFalse(tracker.reminder_due(599, 300))
        self.assertFalse(tracker.reminder_due(10_000, 0))


class UpdateBypassTests(unittest.TestCase):
    def test_enter_remind_and_leave(self) -> None:
        bot = FakeBot(reminder_seconds=300)
        self.assertEqual(update_bypass(bot, reading("OL"), 0, True), [])

        messages = update_bypass(bot, reading("OL BYPASS"), 5, False)
        self.assertEqual(len(messages), 1)
        self.assertIn("UPS IN BYPASS MODE", messages[0])
        self.assertIn("Reminders every 5m 0s", messages[0])

        self.assertEqual(update_bypass(bot, reading("OL BYPASS"), 100, False), [])
        messages = update_bypass(bot, reading("OL BYPASS"), 305, False)
        self.assertEqual(len(messages), 1)
        self.assertIn("STILL IN BYPASS", messages[0])
        self.assertIn("In bypass for:</b> 5m 0s", messages[0])

        messages = update_bypass(bot, reading("OL"), 905, False)
        self.assertEqual(len(messages), 1)
        self.assertIn("LEFT BYPASS MODE", messages[0])
        self.assertIn("Bypass duration:</b> 15m 0s", messages[0])
        self.assertIsNone(bot.bypass_tracker)

    def test_already_in_bypass_at_startup_is_flagged(self) -> None:
        bot = FakeBot()
        messages = update_bypass(bot, reading("OL BYPASS"), 0, True)
        self.assertIn("already in bypass when the monitor started", messages[0])
        messages = update_bypass(bot, reading("OL"), 60, False)
        self.assertIn("at least 1m 0s", messages[0])


class ReminderSettingTests(unittest.TestCase):
    def test_reminder_interval_persists_alongside_price(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            store = SettingsStore(Path(temporary) / "settings.json")
            self.assertEqual(store.load_bypass_reminder_seconds(600), 600)
            store.save_bypass_reminder_seconds(1800)
            self.assertEqual(store.load_bypass_reminder_seconds(600), 1800)
            store.save_bypass_reminder_seconds(0)
            self.assertEqual(store.load_bypass_reminder_seconds(600), 0)


if __name__ == "__main__":
    unittest.main()

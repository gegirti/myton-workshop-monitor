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
        self.config = types.SimpleNamespace(
            ups_watts=2700, overload_load_percent=100, overload_clear_seconds=30
        )
        self.bypass_reminder_seconds = reminder_seconds
        self.bypass_tracker = None


class AlertReasonTests(unittest.TestCase):
    def test_load_above_limit_triggers_even_without_flags(self) -> None:
        # Real MYTON-3000 reading while beeping: no OVER/BYPASS flag.
        self.assertEqual(
            bypass.alert_reasons(reading("OL CHRG", "111"), 100),
            ["load 111% is above 100%"],
        )

    def test_normal_reading_and_flags(self) -> None:
        self.assertEqual(bypass.alert_reasons(reading("OL CHRG", "100"), 100), [])
        self.assertEqual(
            bypass.alert_reasons(reading("OL BYPASS", "40"), 100),
            ["UPS reports BYPASS"],
        )
        self.assertEqual(
            bypass.alert_reasons(reading("OL OVER", "40"), 100),
            ["UPS reports OVERLOAD"],
        )


class BypassTrackerTests(unittest.TestCase):
    def test_summary_has_duration_peak_and_average(self) -> None:
        tracker = BypassTracker(0, T0, reading("OL", "105", "228"), ["x"])
        tracker.sample(10, T0 + timedelta(seconds=10), reading("OL", "120", "235"), True)
        tracker.sample(40, T0 + timedelta(seconds=40), reading("OL", "60", "231"), False)
        tracker.sample(70, T0 + timedelta(seconds=70), reading("OL", "60", "231"), False)
        self.assertTrue(tracker.cleared(70, 30))
        summary = tracker.finish(70, T0 + timedelta(seconds=70))

        # The episode ends when the load dropped (40 s), not after the hold time.
        self.assertEqual(summary.duration_seconds, 40)
        self.assertEqual(summary.ended_at, T0 + timedelta(seconds=40))
        self.assertEqual(summary.peak_load_percent, 120)
        self.assertEqual(summary.peak_at, T0 + timedelta(seconds=10))
        # 105% for 10 s, 120% for 30 s
        self.assertAlmostEqual(summary.average_load_percent, (1050 + 3600) / 40)
        self.assertEqual(summary.min_input_voltage, 228)
        self.assertEqual(summary.max_input_voltage, 235)

        text = bypass.left_message(summary, reading("OL"), 2700)
        self.assertIn("UPS BACK TO NORMAL", text)
        self.assertIn("duration:</b> 0m 40s", text)
        self.assertIn("120% (~3240 W), 20% / ~540 W over rating at 14:00:10", text)
        self.assertIn("228–235 V", text)

    def test_short_dip_does_not_end_episode(self) -> None:
        tracker = BypassTracker(0, T0, reading("OL", "105"), ["x"])
        tracker.sample(5, T0, reading("OL", "99"), False)
        self.assertFalse(tracker.cleared(20, 30))
        tracker.sample(20, T0, reading("OL", "104"), True)
        self.assertIsNone(tracker.clear_since)
        self.assertFalse(tracker.cleared(60, 30))

    def test_reminders_follow_interval_and_can_be_off(self) -> None:
        tracker = BypassTracker(0, T0, reading("OL", "105"), ["x"])
        self.assertFalse(tracker.reminder_due(299, 300))
        self.assertTrue(tracker.reminder_due(300, 300))
        tracker.mark_reminded(300)
        self.assertFalse(tracker.reminder_due(599, 300))
        self.assertFalse(tracker.reminder_due(10_000, 0))


class UpdateBypassTests(unittest.TestCase):
    def test_overload_alert_reminder_and_back_to_normal(self) -> None:
        bot = FakeBot(reminder_seconds=300)
        self.assertEqual(update_bypass(bot, reading("OL CHRG", "80"), 0, True), [])

        messages = update_bypass(bot, reading("OL CHRG", "111"), 5, False)
        self.assertEqual(len(messages), 1)
        self.assertIn("UPS OVERLOAD / BYPASS", messages[0])
        self.assertIn("load 111% is above 100%", messages[0])
        self.assertIn("Reminders every 5m 0s", messages[0])

        self.assertEqual(update_bypass(bot, reading("OL CHRG", "112"), 100, False), [])
        messages = update_bypass(bot, reading("OL CHRG", "111"), 305, False)
        self.assertEqual(len(messages), 1)
        self.assertIn("STILL OVERLOADED", messages[0])
        self.assertIn("For:</b> 5m 0s", messages[0])

        # Load drops: nothing until it has stayed normal for 30 s.
        self.assertEqual(update_bypass(bot, reading("OL CHRG", "70"), 905, False), [])
        self.assertEqual(update_bypass(bot, reading("OL CHRG", "70"), 920, False), [])
        messages = update_bypass(bot, reading("OL CHRG", "70"), 935, False)
        self.assertEqual(len(messages), 1)
        self.assertIn("UPS BACK TO NORMAL", messages[0])
        self.assertIn("duration:</b> 15m 0s", messages[0])
        self.assertIn("112% (~3024 W)", messages[0])
        self.assertIsNone(bot.bypass_tracker)

    def test_already_overloaded_at_startup_is_flagged(self) -> None:
        bot = FakeBot()
        messages = update_bypass(bot, reading("OL BYPASS"), 0, True)
        self.assertIn("already active when the monitor started", messages[0])
        update_bypass(bot, reading("OL"), 60, False)
        messages = update_bypass(bot, reading("OL"), 90, False)
        self.assertIn("at least 1m 0s", messages[0])
        self.assertIn("UPS reported BYPASS:</b> yes", messages[0])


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

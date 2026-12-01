import sys
import types
import unittest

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

from monitor import bypass_message, bypass_transition


class BypassAlertTests(unittest.TestCase):
    def test_detects_entering_and_leaving_bypass(self) -> None:
        self.assertEqual(bypass_transition({"OL"}, {"OL", "BYPASS"}), "entered")
        self.assertEqual(bypass_transition({"BYPASS"}, {"OL", "CHRG"}), "cleared")

    def test_no_transition_while_state_unchanged(self) -> None:
        self.assertIsNone(bypass_transition({"OL"}, {"OL", "CHRG"}))
        self.assertIsNone(bypass_transition({"OL", "BYPASS"}, {"BYPASS", "OL"}))

    def test_messages_include_state_and_load(self) -> None:
        data = {
            "ups.status": "OL BYPASS",
            "ups.load": "40",
            "input.voltage": "231.0",
            "battery.charge": "100",
        }
        entered = bypass_message("entered", data, 2700)
        self.assertIn("BYPASS MODE", entered)
        self.assertIn("NOT protected", entered)
        self.assertIn("40% (~1080 W)", entered)
        self.assertIn("231.0 V", entered)

        cleared = bypass_message("cleared", {"ups.status": "OL"}, 2700)
        self.assertIn("LEFT BYPASS MODE", cleared)
        self.assertIn("Online", cleared)


if __name__ == "__main__":
    unittest.main()

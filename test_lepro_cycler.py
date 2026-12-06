"""Unit tests for lepro_cycler.py (no network or credentials required)."""

from __future__ import annotations

from datetime import date, datetime
import json
from pathlib import Path
import tempfile
import unittest
from zoneinfo import ZoneInfo

import lepro_cycler as lc


class LeproCyclerTests(unittest.TestCase):
    def test_encode_e1_solid_and_white(self) -> None:
        self.assertEqual(
            lc.encode_e1_solid_hex("#ff00aa", length=30),
            "N01:P10001FF00AAF210001001EU3V3000640000E1;",
        )
        self.assertEqual(
            lc.encode_e1_white_kelvin(2700, length=30),
            "N01:P40001FF00F210001001EU3V3000640000E1;",
        )
        self.assertEqual(
            lc.encode_e1_white_kelvin(6500, length=60),
            "N01:P40001FFFFF210001003CU3V3000640000E1;",
        )

    def test_speed_and_effect_variants(self) -> None:
        slow = lc.speed_to_hex(15)
        fast = lc.speed_to_hex(95)
        self.assertGreater(int(slow, 16), int(fast, 16))
        for eff in ("solid", "breath", "gradient", "clockwise", "counterclockwise", "circular"):
            payload = lc.encode_e1_effect(["#FF0000", "#00FF00"], effect=eff, speed=60, length=15)
            self.assertTrue(payload.startswith("N01:P10002FF000000FF00F21000200080007U3V3"))
            self.assertTrue(payload.endswith(";"))

    def test_holiday_calendar(self) -> None:
        self.assertEqual(lc.easter_sunday(2026), date(2026, 4, 5))
        self.assertEqual(lc.easter_sunday(2027), date(2027, 3, 28))
        self.assertEqual(lc.active_holiday_for_date(date(2026, 12, 6)), "christmas")
        self.assertEqual(lc.active_holiday_for_date(date(2026, 12, 31)), "new_year")
        self.assertEqual(lc.active_holiday_for_date(date(2027, 1, 1)), "new_year")
        self.assertEqual(lc.active_holiday_for_date(date(2027, 1, 4)), "christmas")
        self.assertEqual(lc.active_holiday_for_date(date(2026, 2, 14)), "valentines")
        self.assertEqual(lc.active_holiday_for_date(date(2026, 3, 17)), "st_patricks")
        self.assertEqual(lc.active_holiday_for_date(date(2026, 4, 5)), "easter")
        self.assertEqual(lc.active_holiday_for_date(date(2026, 10, 31)), "halloween")
        self.assertEqual(lc.active_holiday_for_date(date(2026, 11, 5)), "bonfire")
        self.assertEqual(lc.active_holiday_for_date(date(2026, 7, 15)), "everyday")

    def test_sunset_to_midnight_london(self) -> None:
        lon = ZoneInfo("Europe/London")
        dec_sunset = lc.compute_sunset_local(date(2026, 12, 6), tz_name="Europe/London")
        self.assertEqual(dec_sunset.hour, 15)
        self.assertTrue(45 <= dec_sunset.minute <= 59)

        june_sunset = lc.compute_sunset_local(date(2026, 6, 21), tz_name="Europe/London")
        self.assertEqual(june_sunset.hour, 21)
        self.assertTrue(15 <= june_sunset.minute <= 30)

        self.assertEqual(
            lc.sunset_to_midnight_action(datetime(2026, 12, 6, 12, 0, tzinfo=lon))[0],
            "skip",
        )
        self.assertEqual(
            lc.sunset_to_midnight_action(datetime(2026, 12, 6, 16, 15, tzinfo=lon))[0],
            "cycle",
        )
        self.assertEqual(
            lc.sunset_to_midnight_action(datetime(2026, 12, 6, 23, 50, tzinfo=lon))[0],
            "cycle",
        )
        self.assertEqual(
            lc.sunset_to_midnight_action(datetime(2026, 12, 7, 0, 10, tzinfo=lon))[0],
            "off",
        )
        self.assertEqual(
            lc.sunset_to_midnight_action(datetime(2026, 12, 7, 2, 0, tzinfo=lon))[0],
            "skip",
        )

    def test_bundled_themes_json_valid_all_holidays(self) -> None:
        themes_file = Path(__file__).resolve().parent / "themes.json"
        for holiday in ("christmas", "halloween", "easter", "valentines", "st_patricks", "bonfire", "new_year", "everyday"):
            loaded = lc.load_themes_file(themes_file, led_length=15, holiday_filter=holiday)
            self.assertGreaterEqual(len(loaded), 4, f"Expected >=4 themes for {holiday}")
            for t in loaded:
                cmd = lc.build_command_values(t, brightness_override_pct=100)
                self.assertEqual(cmd["d1"], 1)
                self.assertEqual(cmd["d2"], 2)
                self.assertEqual(cmd["d52"], 1000)

    def test_choose_next_theme_advances_from_active_d50(self) -> None:
        themes = [
            lc.ThemeEntry("A", "d50", "P_A", 1000, "christmas", "a"),
            lc.ThemeEntry("B", "d50", "P_B", 1000, "christmas", "b"),
            lc.ThemeEntry("C", "d50", "P_C", 1000, "christmas", "c"),
        ]
        self.assertEqual(lc.choose_next_theme(themes, {"d50": "P_A"}).name, "B")
        self.assertEqual(lc.choose_next_theme(themes, {"d50": "P_C"}).name, "A")
        self.assertEqual(lc.choose_next_theme(themes, {}, requested_theme="b").name, "B")


if __name__ == "__main__":
    unittest.main()

"""Unit tests for lepro_cycler.py (no network or credentials required)."""

from __future__ import annotations

from datetime import datetime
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

    def test_extract_themes_e1_family_and_fallback(self) -> None:
        scenes = [
            {
                "cid": 1,
                "name": "Christmas",
                "striplight": {
                    "dp": "d50",
                    "res": "N01:FAKE_CHRISTMAS;",
                    "scene": "brightness=850",
                },
            },
            {
                "cid": 2,
                "name": "Aurora",
                "neonlight": {
                    "dp": "d50",
                    "res": "N01:FAKE_AURORA;",
                    "scene": "brightness=700",
                },
            },
            {
                "cid": 3,
                "name": "DuplicatePayload",
                "striplight": {"dp": "d50", "res": "N01:FAKE_CHRISTMAS;"},
            },
        ]
        themes = lc.extract_themes_from_scenes(scenes, "striplight")
        self.assertEqual([t.name for t in themes], ["Christmas", "Aurora"])
        self.assertEqual(themes[0].brightness, 850)
        self.assertEqual(themes[1].brightness, 700)

    def test_choose_next_theme_advances_from_active_d50(self) -> None:
        themes = [
            lc.ThemeEntry("A", "d50", "P_A", 1000),
            lc.ThemeEntry("B", "d50", "P_B", 800),
            lc.ThemeEntry("C", "d50", "P_C", 600),
        ]
        self.assertEqual(lc.choose_next_theme(themes, {"d50": "P_A"}).name, "B")
        self.assertEqual(lc.choose_next_theme(themes, {"d50": "P_C"}).name, "A")
        self.assertEqual(
            lc.choose_next_theme(themes, {}, now_ts=900 * 1, interval_minutes=15).name,
            "B",
        )
        self.assertEqual(
            lc.choose_next_theme(themes, {}, requested_theme="c").name,
            "C",
        )

    def test_build_command_values(self) -> None:
        t = lc.ThemeEntry("Aurora", "d50", "N01:TEST;", 750)
        self.assertEqual(
            lc.build_command_values(t),
            {"d1": 1, "d2": 2, "d50": "N01:TEST;", "d52": 750},
        )
        self.assertEqual(
            lc.build_command_values(t, brightness_override_pct=50),
            {"d1": 1, "d2": 2, "d50": "N01:TEST;", "d52": 500},
        )

    def test_active_hours_same_day_and_overnight(self) -> None:
        ny = ZoneInfo("America/New_York")
        self.assertTrue(lc.parse_active_hours("17:00-23:30", "America/New_York", datetime(2026, 11, 28, 19, 0, tzinfo=ny)))
        self.assertFalse(lc.parse_active_hours("17:00-23:30", "America/New_York", datetime(2026, 11, 28, 14, 0, tzinfo=ny)))
        self.assertTrue(lc.parse_active_hours("18:00-01:00", "America/New_York", datetime(2026, 11, 29, 0, 30, tzinfo=ny)))
        self.assertFalse(lc.parse_active_hours("18:00-01:00", "America/New_York", datetime(2026, 11, 28, 12, 0, tzinfo=ny)))

    def test_load_themes_file_mixed_formats(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "themes.json"
            p.write_text(
                json.dumps(
                    [
                        {"name": "Saved", "datapoint": "d50", "payload": "N01:X;", "brightness": 900},
                        {"name": "Blue", "hex": "#0000FF", "brightness": 800},
                        {"name": "Warm", "kelvin": 2700, "brightness": 600},
                        {
                            "name": "Rainbow",
                            "colors": ["#FF0000", "#00FF00", "#0000FF"],
                            "effect": "clockwise",
                            "speed": 50,
                            "brightness": 1000,
                        },
                    ]
                ),
                encoding="utf-8",
            )
            loaded = lc.load_themes_file(p, led_length=15)
            self.assertEqual(len(loaded), 4)
            self.assertEqual(loaded[0].payload, "N01:X;")
            self.assertEqual(loaded[1].payload, "N01:P100010000FFF210001000FU3V3000640000E1;")
            self.assertEqual(loaded[2].payload, "N01:P40001FF00F210001000FU3V3000640000E1;")
            self.assertTrue(loaded[3].payload.startswith("N01:P10003FF000000FF000000FFF210003000500050005U3V300164"))
            self.assertTrue(loaded[3].payload.endswith("E1;"))

    def test_speed_and_effect_variants(self) -> None:
        slow = lc.speed_to_hex(15)
        fast = lc.speed_to_hex(95)
        self.assertGreater(int(slow, 16), int(fast, 16))
        for eff in ("solid", "breath", "gradient", "clockwise", "counterclockwise", "circular"):
            payload = lc.encode_e1_effect(["#FF0000", "#00FF00"], effect=eff, speed=60, length=15)
            self.assertTrue(payload.startswith("N01:P10002FF000000FF00F21000200080007U3V3"))
            self.assertTrue(payload.endswith(";"))


if __name__ == "__main__":
    unittest.main()

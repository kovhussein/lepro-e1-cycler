"""Unit tests for lepro_cycler.py (no network or credentials required)."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
import unittest
from zoneinfo import ZoneInfo

import lepro_cycler as lc


class LeproCyclerTests(unittest.TestCase):
    def test_weighted_comet_segments_exact_length(self) -> None:
        segs = [("#FFFFFF", 1), ("#FF0022", 1), ("#990011", 1), ("#220000", 1), ("#000000", 11)]
        payload = lc.encode_e1_segments(segs, effect="clockwise", speed=96, length=15)
        self.assertTrue(
            payload.startswith(
                "N01:P10005FFFFFFFF0022990011220000000000F2100050001000100010001000BU3V300164"
            )
        )
        self.assertTrue(payload.endswith("E1;"))

        # Scales cleanly to 30-LED strip too
        payload30 = lc.encode_e1_segments(segs, effect="clockwise", speed=96, length=30)
        self.assertIn("00020002000200020016", payload30)

    def test_dual_strip_mirror_and_complement(self) -> None:
        spec = lc.ThemeSpec(
            name="Twin Comets",
            effect="clockwise",
            speed=95,
            dual_mode="mirror",
            segments=(("#FFFFFF", 1), ("#FF0000", 2), ("#000000", 12)),
            segments_b=(("#FFFFFF", 1), ("#00FF00", 2), ("#000000", 12)),
        )
        p0 = lc.render_theme_for_strip(spec, 15, strip_index=0).payload
        p1 = lc.render_theme_for_strip(spec, 15, strip_index=1).payload
        self.assertIn("FF0000", p0)
        self.assertIn("00164", p0)  # clockwise
        self.assertIn("00FF00", p1)
        self.assertIn("00264", p1)  # counterclockwise mirror!

    def test_select_all_e1_devices(self) -> None:
        devs = [
            {"did": "1", "name": "garden string light", "series": "E1-60", "type": 1},
            {"did": "2", "name": "string light", "series": "E1-60", "type": 1},
            {"did": "3", "name": "plug", "series": "P1", "type": 2},
        ]
        selected = lc.select_target_devices(devs, None, None)
        self.assertEqual([d["did"] for d in selected], ["1", "2"])

    def test_holiday_calendar(self) -> None:
        self.assertEqual(lc.easter_sunday(2026), date(2026, 4, 5))
        self.assertEqual(lc.active_holiday_for_date(date(2026, 12, 6)), "christmas")
        self.assertEqual(lc.active_holiday_for_date(date(2026, 12, 31)), "new_year")
        self.assertEqual(lc.active_holiday_for_date(date(2026, 10, 31)), "halloween")
        self.assertEqual(lc.active_holiday_for_date(date(2026, 11, 5)), "bonfire")
        self.assertEqual(lc.active_holiday_for_date(date(2026, 7, 15)), "everyday")

    def test_sunset_to_midnight_london(self) -> None:
        lon = ZoneInfo("Europe/London")
        self.assertEqual(lc.sunset_to_midnight_action(datetime(2026, 12, 6, 12, 0, tzinfo=lon))[0], "skip")
        self.assertEqual(lc.sunset_to_midnight_action(datetime(2026, 12, 6, 16, 15, tzinfo=lon))[0], "cycle")
        self.assertEqual(lc.sunset_to_midnight_action(datetime(2026, 12, 7, 0, 10, tzinfo=lon))[0], "off")

    def test_bundled_themes_json_all_holidays_and_dual_strips(self) -> None:
        themes_file = Path(__file__).resolve().parent / "themes.json"
        for holiday in ("christmas", "halloween", "easter", "valentines", "st_patricks", "bonfire", "new_year", "everyday"):
            specs = lc.load_theme_specs(themes_file, holiday_filter=holiday)
            self.assertGreaterEqual(len(specs), 4, f"Expected >=4 themes for {holiday}")
            for s in specs:
                # Verify exact 45-bulb garden string light AND 15-bulb front string light encoding
                for strip_idx, strip_len in ((0, 45), (1, 15)):
                    rendered = lc.render_theme_for_strip(s, strip_len, strip_index=strip_idx)
                    cmd = lc.build_command_values(rendered, brightness_override_pct=100)
                    self.assertEqual(cmd["d1"], 1)
                    self.assertEqual(cmd["d2"], 2)
                    self.assertEqual(cmd["d52"], 1000)
                    self.assertTrue(cmd["d50"].startswith("N01:P1"))
                    self.assertTrue(cmd["d50"].endswith(";"))
                    # Parse F21 lengths block and confirm total LED count sums EXACTLY to strip_len!
                    f21 = cmd["d50"].rsplit("F21", 1)[1].split("U3V3")[0]
                    count = int(f21[:4], 16)
                    lengths = [int(f21[4 + 4 * i : 8 + 4 * i], 16) for i in range(count)]
                    self.assertEqual(sum(lengths), strip_len, f"{s.name} ({strip_len} LEDs) length mismatch")

    def test_stories_json_acts_and_transitions(self) -> None:
        base_dir = Path(__file__).resolve().parent
        for fname in ("stories_mode1.json", "stories_mode2.json"):
            stories_file = base_dir / fname
            self.assertTrue(stories_file.is_file(), f"Missing {fname}")
            for holiday in ("christmas", "everyday", "halloween", "bonfire", "new_year", "easter", "valentines", "st_patricks"):
                acts = lc.load_story_acts(stories_file, holiday)
                self.assertGreaterEqual(len(acts), 2)
                for pct in (0.05, 0.35, 0.65, 0.92):
                    act_name, specs = lc.specs_for_evening_progress(acts, holiday, pct)
                    self.assertTrue(act_name)
                    self.assertGreaterEqual(len(specs), 1)
                    for s in specs:
                        for strip_idx, strip_len in ((0, 45), (1, 15)):
                            pix = lc.render_pixels_for_strip(s, strip_len, strip_index=strip_idx)
                            self.assertEqual(len(pix), strip_len)
                            rendered = lc.render_theme_for_strip(s, strip_len, strip_index=strip_idx)
                            cmd = lc.build_command_values(rendered, brightness_override_pct=100)
                            self.assertEqual(cmd["d52"], 1000)

        # Verify all 6 transition types produce exact-length valid hex frames
        prev_pix = ["#FF0000"] * 45
        next_pix = ["#00AA33"] * 45
        for trans in ("crossfade", "curtain_wipe", "center_bloom", "dip_to_ember", "ripple_wave", "converge_inward"):
            frames = lc.build_transition_frames(prev_pix, next_pix, transition=trans, steps=5)
            self.assertGreaterEqual(len(frames), 3)
            for frame in frames:
                self.assertEqual(len(frame), 45)
                enc = lc.encode_e1_pixels(frame, effect="solid", speed=10)
                self.assertTrue(enc.startswith("N01:P1"))
                self.assertTrue(enc.endswith(";"))


if __name__ == "__main__":
    unittest.main()

import os
import stat
import tempfile
import unittest

from helpers import A, B, NULLS, at, fixture, meter, with_meters
from quotawatch import bar
from quotawatch.merge import merge


def view(snaps, now, errors=()):
    return merge(snaps, list(errors), now)


class TestSegment(unittest.TestCase):
    def setUp(self):
        self.a, self.b = fixture(A), fixture(B)

    def test_golden_host_a(self):
        now = at("2026-11-28T08:00:00Z")
        self.assertEqual(bar.segment(view([self.a], now), now),
                         "C 5h 91% 2h00m · X wk 15% 5d18h · G 3p 100% 3d13h !2")

    def test_golden_merged(self):
        now = at("2026-11-28T08:00:30Z")
        # host b's store is 45 min old: '~'
        self.assertEqual(bar.segment(view([self.a, self.b], now), now),
                         "C 5h 91% 1h59m · X wk 15% 5d17h · G 3p 100% 3d13h !2 ~")

    def test_host_b_alone(self):
        now = at("2026-11-28T08:00:30Z")
        self.assertEqual(bar.segment(view([self.b], now), now), "C wk 63% 4d01h · X wk 14% 5d17h ~")

    def test_scoped_meter_shown_only_when_tighter(self):
        # after the 5h reset, the per-model weekly meter (66%) is tighter than the weekly (62%)
        now = at("2026-11-28T10:00:01Z")
        self.assertTrue(bar.segment(view([self.a], now), now).startswith("C wk Fable 66% 3d23h · "))
        tie = with_meters(self.a, [meter(m, used_percent=91.0) if m["id"].startswith("anthropic.seven_day.model")
                                   else m for m in self.a["meters"]])
        now = at("2026-11-28T08:00:00Z")
        self.assertTrue(bar.segment(view([tie], now), now).startswith("C 5h 91%"))

    def test_view_aged_at_render_time(self):
        v = view([self.a], at("2026-11-28T08:00:00Z"))
        later = at("2026-11-28T09:00:00Z")
        self.assertTrue(bar.segment(v, later).startswith("C 5h 91% 1h00m"))

    def test_stale_boundary_is_the_contract_rule(self):
        # host a's Codex weekly reading was observed 07:19:00; stale strictly after 6 h
        fresh, stale = at("2026-11-28T13:19:00Z"), at("2026-11-28T13:19:01Z")
        self.assertIn("X wk 15%", bar.segment(view([self.a], fresh), fresh))
        self.assertIn("X ?", bar.segment(view([self.a], stale), stale))

    def test_all_expired_or_stale(self):
        now = at("2026-12-05T00:00:00Z")
        self.assertEqual(bar.segment(view([self.a], now), now), "C ? · X ? · G ? !2 ~")

    def test_all_failed(self):
        now = at("2026-11-28T08:00:00Z")
        v = view([], now, [("ssh:a", "timed out"), ("ssh:b", "exit 255: x")])
        self.assertEqual(bar.segment(v, now), "quota ? ~")
        self.assertEqual(bar.i3bar_block(v, now)["color"], None)

    def test_one_failed_host_marks_stale(self):
        now = at("2026-11-28T08:00:00Z")
        self.assertTrue(bar.segment(view([self.a], now, [("ssh:b", "x")]), now).endswith("!2 ~"))

    def test_github_only_snapshot(self):
        now = at("2026-11-28T08:00:00Z")
        # nulls fixture: github (not shown) and an expired openai meter
        self.assertEqual(bar.segment(view([fixture(NULLS)], now), now), "X ? !1 ~")

    def test_length_bound(self):
        now = at("2026-11-28T08:00:00Z")
        base = self.a["meters"][0]
        long = with_meters(self.a, [
            meter(base, id="anthropic.five_hour", label="Claude abcdefgh"),
            meter(base, id="openai", provider="openai", label="Codex abcdefghi", window_minutes=10080),
            meter(base, id="google.x", provider="google", label="Agy abcdefghijk"),
        ])
        v = view([long], now, [("ssh:b", "x")])
        text = bar.segment(v, now)
        self.assertEqual(text, "C abcdefgh 91% · X abcdefghi 91% · G abcdefghijk 91% !2 ~")
        self.assertLessEqual(len(text), bar.MAX_LEN)
        self.assertTrue(text.endswith("!2 ~"), text)
        self.assertLessEqual(len(bar.i3bar_block(v, now)["short_text"]), bar.MAX_LEN)


class TestBlock(unittest.TestCase):
    def colour_at(self, pct):
        a = fixture(A)
        m = meter(a["meters"][0], used_percent=pct)
        now = at("2026-11-28T08:00:00Z")
        return bar.i3bar_block(view([with_meters(a, [m])], now), now)

    def test_thresholds(self):
        self.assertIsNone(self.colour_at(74.9)["color"])
        self.assertEqual(self.colour_at(75)["color"], bar.YELLOW)
        self.assertEqual(self.colour_at(89.9)["color"], bar.YELLOW)
        self.assertEqual(self.colour_at(90)["color"], bar.RED)

    def test_fields(self):
        b = self.colour_at(42)
        self.assertEqual(b["full_text"], "C 5h 42% 2h00m !2")
        self.assertEqual(b["short_text"], "C 5h 42% !2")


class TestRounding(unittest.TestCase):
    def test_half_up_like_ble(self):
        self.assertEqual([bar.percent(x) for x in (0, 0.5, 1.5, 2.5, 74.49, 90.5, 100)],
                         ["0%", "1%", "2%", "3%", "74%", "91%", "100%"])


class TestWrite(unittest.TestCase):
    def test_atomic_private_write(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "quotawatch", "i3status")
            bar.write_segment(path, "C 5h 91%")
            bar.write_segment(path, "C 5h 92%")
            with open(path, encoding="utf-8") as f:
                self.assertEqual(f.read(), "C 5h 92%")
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(path)).st_mode), 0o700)
            self.assertEqual(os.listdir(os.path.dirname(path)), ["i3status"])

    def test_existing_parent_mode_untouched(self):
        with tempfile.TemporaryDirectory() as d:
            os.chmod(d, 0o755)
            bar.write_segment(os.path.join(d, "line"), "x")
            self.assertEqual(stat.S_IMODE(os.stat(d).st_mode), 0o755)


class TestDuration(unittest.TestCase):
    def test_forms(self):
        self.assertEqual([bar.duration(s) for s in (None, -5, 42, 60, 3599, 7200, 86399, 86400, 496800)],
                         [None, "0s", "42s", "1m", "59m", "2h00m", "23h59m", "1d00h", "5d18h"])


if __name__ == "__main__":
    unittest.main()

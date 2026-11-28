import copy
import os
import stat
import tempfile
import unittest
from unittest import mock
from datetime import timedelta, timezone

from helpers import A, B, NULLS, at, fixture, meter, with_meters
from quotawatch import bar, contract
from quotawatch.merge import merge


UTC = timezone.utc
NOW = at("2026-11-28T08:00:00Z")


def seg(v, now, **kw):
    return bar.segment(v, now, tz=kw.pop("tz", UTC), **kw)


def block(v, now, **kw):
    return bar.i3bar_block(v, now, tz=kw.pop("tz", UTC), **kw)


def view(snaps, now, errors=()):
    return merge(snaps, list(errors), now)


class TestSegment(unittest.TestCase):
    def setUp(self):
        self.a, self.b = fixture(A), fixture(B)

    def test_golden_host_a(self):
        now = at("2026-11-28T08:00:00Z")
        self.assertEqual(seg(view([self.a], now), now),
                         "C 5h 91% 2h00m · X wk 15% 5d18h · G 3p 100% 3d13h !2 Sat 08:00")

    def test_golden_merged(self):
        now = at("2026-11-28T08:00:30Z")
        # host b's store is 45 min old: '~'
        self.assertEqual(seg(view([self.a, self.b], now), now),
                         "C 5h 91% 1h59m · X wk 15% 5d17h · G 3p 100% 3d13h !2 ~ Sat 08:00")

    def test_host_b_alone(self):
        now = at("2026-11-28T08:00:30Z")
        self.assertEqual(seg(view([self.b], now), now), "C wk 63% 4d01h · X wk 14% 5d17h ~ Sat 08:00")

    def test_scoped_meter_shown_only_when_tighter(self):
        # after the 5h reset, the per-model weekly meter (66%) is tighter than the weekly (62%)
        now = at("2026-11-28T10:00:01Z")
        self.assertTrue(seg(view([self.a], now), now).startswith("C wk Fable 66% · "))
        tie = with_meters(self.a, [meter(m, used_percent=91.0) if m["id"].startswith("anthropic.seven_day.model")
                                   else m for m in self.a["meters"]])
        now = at("2026-11-28T08:00:00Z")
        self.assertTrue(seg(view([tie], now), now).startswith("C 5h 91%"))

    def test_view_aged_at_render_time(self):
        v = view([self.a], at("2026-11-28T08:00:00Z"))
        later = at("2026-11-28T09:00:00Z")
        self.assertTrue(seg(v, later).startswith("C 5h 91% 1h00m"))

    def test_stale_boundary_is_the_contract_rule(self):
        # host a's Codex weekly reading was observed 07:19:00; stale strictly after 6 h
        fresh, stale = at("2026-11-28T13:19:00Z"), at("2026-11-28T13:19:01Z")
        self.assertIn("X wk 15%", seg(view([self.a], fresh), fresh))
        self.assertIn("X ?", seg(view([self.a], stale), stale))

    def test_all_expired_or_stale(self):
        now = at("2026-12-05T00:00:00Z")
        self.assertEqual(seg(view([self.a], now), now), "C ? · X ? · G ? !2 ~ Sat 00:00")

    def test_all_failed(self):
        now = at("2026-11-28T08:00:00Z")
        v = view([], now, [("ssh:a", "timed out"), ("ssh:b", "exit 255: x")])
        self.assertEqual(seg(v, now), "quota ? ~ Sat 08:00")
        self.assertEqual(block(v, now)["color"], None)

    def test_one_failed_host_marks_stale(self):
        now = at("2026-11-28T08:00:00Z")
        self.assertTrue(seg(view([self.a], now, [("ssh:b", "x")]), now).endswith("!2 ~ Sat 08:00"))

    def test_github_only_snapshot(self):
        now = at("2026-11-28T08:00:00Z")
        # nulls fixture: github (not shown) and an expired openai meter
        self.assertEqual(seg(view([fixture(NULLS)], now), now), "X ? !1 ~ Sat 08:00")

    def test_length_bound(self):
        now = at("2026-11-28T08:00:00Z")
        base = self.a["meters"][0]
        long = with_meters(self.a, [
            meter(base, id="anthropic.five_hour", label="Claude abcdefgh"),
            meter(base, id="openai", provider="openai", label="Codex abcdefghi", window_minutes=10080),
            meter(base, id="google.x", provider="google", label="Agy abcdefghijk"),
        ])
        v = view([long], now, [("ssh:b", "x")])
        text = seg(v, now)
        self.assertEqual(text, "C abcdefgh 91% · X abcdefghi 91% · … !2 ~ Sat 08:00")
        self.assertLessEqual(len(text), bar.MAX_LEN)
        self.assertTrue(text.endswith("!2 ~ Sat 08:00"), text)
        self.assertLessEqual(len(block(v, now)["short_text"]), bar.MAX_LEN)


class TestUnavailable(unittest.TestCase):
    """Council round 1: a failed or dropped provider is '?', and host errors set '~'."""

    def setUp(self):
        self.a, self.now = fixture(A), at("2026-11-28T08:00:00Z")

    def test_failed_reader_is_question_mark_not_absent(self):
        snap = copy.deepcopy(self.a)
        snap["meters"] = [m for m in snap["meters"] if m["provider"] != "anthropic"]
        snap["errors"] = {"meters.anthropic": "reader failed"}
        text = seg(view([contract.validate_snapshot(snap)], self.now), self.now)
        self.assertEqual(text, "C ? · X wk 15% 5d18h · G 3p 100% 3d13h !2 ~ Sat 08:00")

    def test_failed_reader_on_one_host_while_another_reports_fresh(self):
        # host a's anthropic reader failed; host b reports anthropic freshly: b's number and '~'
        a = copy.deepcopy(self.a)
        a["meters"] = [m for m in a["meters"] if m["provider"] != "anthropic"]
        a["errors"] = {"meters.anthropic": "reader failed"}
        now = at("2026-11-28T08:00:30Z")
        text = seg(view([contract.validate_snapshot(a), fixture(B)], now), now)
        self.assertEqual(text, "C wk 63% 4d01h · X wk 15% 5d17h · G 3p 100% 3d13h !2 ~ Sat 08:00")

    def test_failed_reader_on_both_hosts(self):
        snaps = []
        for snap in (self.a, fixture(B)):
            s = copy.deepcopy(snap)
            s["meters"] = [m for m in s["meters"] if m["provider"] != "anthropic"]
            s["errors"] = {"meters.anthropic": "reader failed"}
            snaps.append(contract.validate_snapshot(s))
        now = at("2026-11-28T08:00:30Z")
        text = seg(view(snaps, now), now)
        self.assertTrue(text.startswith("C ? · X wk 15%"), text)
        self.assertTrue(text.endswith(" ~ Sat 08:00"), text)

    def test_only_scoped_fresh_is_question_mark(self):
        # every anthropic account-wide reading expired; the scoped weekly Fable one is still fresh
        now = at("2026-11-28T10:00:01Z")
        meters = [m for m in self.a["meters"] if m["id"] != "anthropic.seven_day"]
        text = seg(view([with_meters(self.a, meters)], now), now)
        self.assertTrue(text.startswith("C ? · X wk 15%"), text)

    def test_dropped_account_wide_reading_is_not_replaced_by_a_scoped_one(self):
        # at 07:50 host a's 5h and weekly readings (07:57) are 420 s ahead; only the
        # scoped Fable reading (06:30) is eligible, and it must not stand in
        early = at("2026-11-28T07:50:00Z")
        text = seg(view([self.a], early), early)
        self.assertTrue(text.startswith("C ? · X wk 15%"), text)
        self.assertNotIn("Fable", text)
        self.assertIn(" ~ ", text)

    def test_stale_marker_by_error_class(self):
        # council round 2: '~' for errors in parts the bar shows, not for routine notes
        cases = {"store": True, "meters": True, "meters.openai": True, "meters.anthropic.statusline": True,
                 "incidents": True, "meters.burn": False, "seats": False, "seats.panes": False,
                 "projects": False, "posture": False}
        for key, marked in cases.items():
            snap = copy.deepcopy(self.a)
            snap["errors"] = {key: "failed"}
            text = seg(view([contract.validate_snapshot(snap)], self.now), self.now)
            with self.subTest(key=key):
                self.assertEqual(text.endswith("!2 ~ Sat 08:00"), marked, text)
                self.assertEqual(text.endswith("!2 Sat 08:00"), not marked, text)

    def test_detail_key_counts_as_provider_trouble(self):
        snap = copy.deepcopy(self.a)
        snap["meters"] = [m for m in snap["meters"] if m["provider"] != "anthropic"]
        snap["errors"] = {"meters.anthropic.statusline": "reader failed"}
        text = seg(view([contract.validate_snapshot(snap)], self.now), self.now)
        self.assertEqual(text, "C ? · X wk 15% 5d18h · G 3p 100% 3d13h !2 ~ Sat 08:00")
        snap["errors"] = {"meters.anthropicx": "x"}  # a different provider name is not anthropic
        self.assertNotIn("C ?", seg(view([snap], self.now), self.now))

    def test_weekday_is_fixed_english(self):
        days = [bar.clock_text(at(f"2026-11-{d:02d}T12:00:00Z"), UTC) for d in range(23, 30)]
        self.assertEqual(days, ["Mon 12:00", "Tue 12:00", "Wed 12:00", "Thu 12:00",
                                "Fri 12:00", "Sat 12:00", "Sun 12:00"])
        import locale
        with mock.patch.object(locale, "nl_langinfo", side_effect=AssertionError("locale read")):
            self.assertEqual(bar.clock_text(NOW, UTC), "Sat 08:00")
        # a writer dead for a day no longer shows a plausible marker
        self.assertNotEqual(bar.clock_text(NOW, UTC), bar.clock_text(NOW + timedelta(days=1), UTC))


class TestFitting(unittest.TestCase):
    """Council round 1: whole groups are dropped, never cut; '~' and the clock stay."""

    def long_view(self, failed=()):
        a = fixture(A)
        base = a["meters"][0]
        snap = with_meters(a, [  # three 15-character labels, the contract's maximum
            meter(base, id="anthropic.five_hour", label="Claude abcdefgh", used_percent=95.0),
            meter(base, id="openai", provider="openai", label="Codex abcdefghi", window_minutes=10080,
                  used_percent=15.0),
            meter(base, id="google.x", provider="google", label="Agy abcdefghijk", used_percent=45.0),
        ])
        return view([snap], NOW, failed)

    def test_lowest_priority_group_goes_whole(self):
        v = self.long_view([("ssh:b", "x")])
        text = seg(v, NOW)
        self.assertEqual(text, "C abcdefgh 95% · X abcdefghi 15% · … !2 ~ Sat 08:00")
        self.assertLessEqual(len(text), bar.MAX_LEN)
        self.assertEqual(seg(v, NOW, clock=False), "C abcdefgh 95% · X abcdefghi 15% · G abcdefghijk 45% !2 ~")
        b = block(v, NOW)
        self.assertEqual((b["full_text"], b["short_text"]), (text, text))

    def test_order_groups_then_incidents_never_stale_or_clock(self):
        parts = [("C " + "a" * 23, None, 1), ("X " + "b" * 23, None, 1), ("G " + "c" * 23, None, 1)]
        self.assertEqual(bar._fit(parts, "!999", "~", "Sat 08:00"), "C " + "a" * 23 + " · … !999 ~ Sat 08:00")
        wide = [("C " + "a" * 50, None, 1)]
        self.assertEqual(bar._fit(wide, "!999", "~", "Sat 08:00"), "… !999 ~ Sat 08:00")
        huge = [("C " + "a" * 50, None, 1)]
        self.assertEqual(bar._fit(huge, "!" + "9" * 60, "~", "Sat 08:00"), "… ~ Sat 08:00")
        for text in (bar._fit(parts, "!999", "~", "Sat 08:00"), bar._fit(wide, "!999", "~", "Sat 08:00")):
            self.assertLessEqual(len(text), bar.MAX_LEN)


class TestClock(unittest.TestCase):
    def setUp(self):
        self.v = view([fixture(A)], NOW)

    def test_clock_is_local_wall_time_in_the_given_zone(self):
        east = timezone(timedelta(hours=5, minutes=30))
        self.assertTrue(seg(self.v, NOW, tz=east).endswith("!2 Sat 13:30"))
        self.assertTrue(seg(self.v, NOW).endswith("!2 Sat 08:00"))
        self.assertTrue(seg(self.v, NOW, clock=False).endswith("3d13h !2"))
        self.assertEqual(block(self.v, NOW, tz=east)["full_text"], seg(self.v, NOW, tz=east))
        self.assertEqual(bar.fallback(NOW, tz=east), "quota ? ~ Sat 13:30")
        self.assertEqual(bar.fallback(NOW, clock=False), "quota ? ~")

    def test_default_zone_is_the_local_one(self):
        self.assertTrue(bar.segment(self.v, NOW).endswith(NOW.astimezone().strftime(" %H:%M")))


class TestBlock(unittest.TestCase):
    def colour_at(self, pct):
        a = fixture(A)
        m = meter(a["meters"][0], used_percent=pct)
        now = at("2026-11-28T08:00:00Z")
        return block(view([with_meters(a, [m])], now), now)

    def test_thresholds(self):
        self.assertIsNone(self.colour_at(74.9)["color"])
        self.assertEqual(self.colour_at(75)["color"], bar.YELLOW)
        self.assertEqual(self.colour_at(89.9)["color"], bar.YELLOW)
        self.assertEqual(self.colour_at(90)["color"], bar.RED)

    def test_fields(self):
        b = self.colour_at(42)
        self.assertEqual(b["full_text"], "C 5h 42% 2h00m !2 Sat 08:00")
        self.assertEqual(b["short_text"], "C 5h 42% !2 Sat 08:00")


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

"""Tests for quotawatch.scrape. Run: cd desktop && python3 -m unittest discover -s tests -v

The recorded bodies are read in place from the Android tests' fixtures; the
numbers asserted are the ones ClaudeParseUsageTest / CodexParseUsageTest assert.
No test touches the network, a display, or a credential.
"""
import argparse
import copy
import http.server
import io
import json
import os
import shutil
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
DESKTOP = HERE.parent
sys.path.insert(0, str(DESKTOP))

from quotawatch import contract, scrape  # noqa: E402
from quotawatch.scrape import ScrapeError  # noqa: E402

ANDROID_FIXTURES = DESKTOP.parent / "companion/app/src/test/resources/fixtures"
NOW_S = "2026-11-12T15:00:00Z"
NOW = datetime(2026, 11, 12, 15, 0, tzinfo=timezone.utc)


def android_fixture(name):
    return json.loads((ANDROID_FIXTURES / name).read_text())


CLAUDE = android_fixture("claude_usage_api_body_2026-11-12.json")
CODEX = android_fixture("codex_wham_usage_rate_limit_2026-11-12.json")


def claude(body):
    return scrape.claude_observation(body, NOW)


def codex(body, dropped=None):
    return scrape.codex_observation(body, NOW, dropped=dropped)


# The recorded Codex body is sanitized: reset_at 1800000000 with reset_after_seconds
# 500000, so the moment it describes is reset_at - reset_after_seconds.
CODEX_SEEN_S = "2027-01-09T13:06:40Z"
CODEX_SEEN = datetime(2027, 1, 9, 13, 6, 40, tzinfo=timezone.utc)
NOW_TS = int(NOW.timestamp())


def codex_rec(body):
    return scrape.codex_observation(body, CODEX_SEEN)


def by_id(obs):
    return {m["id"]: m for m in obs["meters"]}


def valid(obs):
    """The contract's verdict, at the observation's own time (freshness is the service's)."""
    return contract.validate_observation(obs, now=contract.parse_time(obs["observed_at"]))


def win(seconds, used, reset_at="half"):
    """A Codex window; by default it resets half a window after NOW."""
    if reset_at == "half":
        reset_at = NOW_TS + (seconds // 2 if isinstance(seconds, int) and seconds > 0 else 3600)
    return {"used_percent": used, "limit_window_seconds": seconds,
            "reset_after_seconds": 1000, "reset_at": reset_at}


def limit(kind, percent, name=None, surface=None, resets="2026-11-14T16:00:00+00:00"):
    scope = None if name is None and surface is None else {
        "model": None if name is None else {"id": None, "display_name": name}, "surface": surface}
    return {"kind": kind, "percent": percent, "resets_at": resets, "scope": scope}


class ClaudeRecordedBody(unittest.TestCase):
    def test_matches_the_hand_built_contract_fixture(self):
        # desktop/tests/fixtures/observation-claude.json was written from this body.
        expected = json.loads((HERE / "fixtures/observation-claude.json").read_text())
        self.assertEqual(claude(CLAUDE), expected)

    def test_weekly_and_scoped_model_values(self):
        # ClaudeParseUsageTest: "claude json alone yields weekly and the scoped model row".
        m = by_id(valid(claude(CLAUDE)))
        self.assertEqual(m["anthropic.seven_day"]["used_percent"], 62)
        self.assertEqual(m["anthropic.seven_day.model.fable"]["used_percent"], 66)
        self.assertEqual(m["anthropic.seven_day"]["resets_at"], "2026-11-14T16:00:00Z")
        self.assertEqual(m["anthropic.seven_day"]["window_minutes"], 10080)
        self.assertNotIn("anthropic.five_hour", m)  # five_hour is null today
        self.assertEqual(len(m), 2)


class ClaudeMapping(unittest.TestCase):
    def test_limits_win_over_the_legacy_objects(self):
        # ClaudeParseUsageTest: "claude json limits list wins over the legacy seven_day field".
        body = copy.deepcopy(CLAUDE)
        body["seven_day"] = {"utilization": 10.0, "resets_at": "2026-11-20T00:00:00+00:00"}
        body["five_hour"] = {"utilization": 90.0, "resets_at": "2026-11-12T18:00:00+00:00"}
        body["limits"].append(limit("session", 38, resets="2026-11-12T17:00:00+00:00"))
        m = by_id(valid(claude(body)))
        # Percent and reset both from the limits entry, never one from each.
        self.assertEqual((m["anthropic.seven_day"]["used_percent"], m["anthropic.seven_day"]["resets_at"]),
                         (62, "2026-11-14T16:00:00Z"))
        self.assertEqual((m["anthropic.five_hour"]["used_percent"], m["anthropic.five_hour"]["resets_at"]),
                         (38, "2026-11-12T17:00:00Z"))

    def test_legacy_fills_in_what_limits_lacks(self):
        # No weekly_all and no session entry: both come from the legacy objects.
        body = {"limits": [limit("weekly_scoped", 66, name="Fable")],
                "five_hour": {"utilization": 22.0, "resets_at": "2026-11-12T17:00:00+00:00"},
                "seven_day": {"utilization": 41.0, "resets_at": "2026-11-14T16:00:00+00:00"}}
        m = by_id(valid(claude(body)))
        self.assertEqual(m["anthropic.five_hour"]["used_percent"], 22.0)
        self.assertEqual(m["anthropic.seven_day"]["used_percent"], 41.0)
        self.assertEqual(m["anthropic.seven_day.model.fable"]["used_percent"], 66)

    def test_legacy_fills_in_when_the_limits_percent_is_unreadable(self):
        for bad in (150, -1, None, "62", True, float("nan")):
            body = copy.deepcopy(CLAUDE)
            body["limits"][0]["percent"] = bad
            body["seven_day"]["utilization"] = 41.0
            m = by_id(valid(claude(body)))
            self.assertEqual(m["anthropic.seven_day"]["used_percent"], 41.0, bad)
        body = copy.deepcopy(CLAUDE)
        del body["limits"][0]["percent"]
        body["seven_day"]["utilization"] = 41.0
        self.assertEqual(by_id(claude(body))["anthropic.seven_day"]["used_percent"], 41.0)
        # A later readable entry of the same kind is used before the legacy object.
        body["limits"].append(limit("weekly_all", 55))
        self.assertEqual(by_id(claude(body))["anthropic.seven_day"]["used_percent"], 55)

    def test_weekly_all_alone_when_seven_day_is_absent_or_unreadable(self):
        for sd in (None, {"utilization": None}, {"utilization": 150}, "junk"):
            body = copy.deepcopy(CLAUDE)
            body["seven_day"] = sd
            m = by_id(valid(claude(body)))
            self.assertEqual(m["anthropic.seven_day"]["used_percent"], 62, sd)
            self.assertEqual(m["anthropic.seven_day"]["resets_at"], "2026-11-14T16:00:00Z")
        body = copy.deepcopy(CLAUDE)
        del body["seven_day"]
        self.assertEqual(by_id(claude(body))["anthropic.seven_day"]["used_percent"], 62)

    def test_every_observation_names_its_scraper(self):
        self.assertEqual(claude(CLAUDE)["source"], "linux-scrape.claude")
        self.assertEqual(codex_rec(CODEX)["source"], "linux-scrape.codex")
        for bad in ("", "Bad Source", "x" * 65):
            with self.assertRaises(ValueError):
                scrape.claude_observation(CLAUDE, NOW, source=bad)

    def test_legacy_five_hour_and_seven_day_when_limits_absent(self):
        # ClaudeParseUsageTest: legacy fields read when limits is absent (22 / 41).
        body = {"limits": None, "five_hour": {"utilization": 22.0, "resets_at": "2026-11-12T17:00:00Z"},
                "seven_day": {"utilization": 41.0}}
        m = by_id(valid(claude(body)))
        self.assertEqual(m["anthropic.five_hour"], {"id": "anthropic.five_hour", "used_percent": 22.0,
                                                    "window_minutes": 300,
                                                    "resets_at": "2026-11-12T17:00:00Z"})
        self.assertEqual(m["anthropic.seven_day"]["used_percent"], 41.0)
        self.assertIsNone(m["anthropic.seven_day"]["resets_at"])  # no reset given: null, not guessed

    def test_session_kind_fills_five_hour(self):
        # ClaudeParseUsageTest: "session kind in limits becomes the 5h row" (38 / 41).
        body = {"limits": [limit("session", 38, resets=None), limit("weekly_all", 41, resets=None)]}
        m = by_id(valid(claude(body)))
        self.assertEqual(m["anthropic.five_hour"]["used_percent"], 38)
        self.assertEqual(m["anthropic.seven_day"]["used_percent"], 41)

    def test_unknown_or_model_less_limits_are_never_named(self):
        # ClaudeParseUsageTest: unknown kind, surface-scoped, and out-of-range are all absent.
        body = {"limits": [limit("monthly_mystery", 77),
                           limit("weekly_scoped", 55, surface={"display_name": "Cowork"}),
                           limit("weekly_scoped", 150, name="Opus"),
                           limit("weekly_scoped", 20, name="Opus", surface="product")]}
        with self.assertRaises(ScrapeError) as cm:
            claude(body)
        self.assertEqual(cm.exception.reason, scrape.SHAPE_CHANGED)
        body["limits"].append(limit("weekly_scoped", 12, name="Opus"))
        self.assertEqual(by_id(claude(body)), {"anthropic.seven_day.model.opus": {
            "id": "anthropic.seven_day.model.opus", "used_percent": 12, "window_minutes": 10080,
            "resets_at": "2026-11-14T16:00:00Z"}})

    def test_model_slugs(self):
        self.assertEqual(scrape.model_slug("Fable"), "fable")
        self.assertEqual(scrape.model_slug("  Claude Opus 4.5 "), "claude_opus_4_5")
        self.assertEqual(scrape.model_slug("--Opus__(new)!"), "opus_new")
        self.assertEqual(scrape.model_slug("Ünïcode"), "n_code")
        self.assertEqual(scrape.model_slug("!!!"), "")
        self.assertEqual(scrape.model_slug("模型"), "")

    def test_empty_slug_and_non_string_names_are_skipped(self):
        body = {"limits": [limit("weekly_scoped", 10, name="!!!"), limit("weekly_scoped", 11, name=""),
                           {"kind": "weekly_scoped", "percent": 12, "scope": {"model": {"display_name": 7}}},
                           {"kind": "weekly_scoped", "percent": 13, "scope": {"model": "Opus"}},
                           {"kind": "weekly_scoped", "percent": 14, "scope": "Opus"},
                           limit("weekly_scoped", 15, name="Spark")]}
        self.assertEqual(list(by_id(valid(claude(body)))), ["anthropic.seven_day.model.spark"])

    def test_one_slug_from_two_spellings_is_omitted_same_spelling_keeps_first(self):
        body = {"limits": [limit("weekly_scoped", 10, name="Opus 4.5"),
                           limit("weekly_scoped", 20, name="Opus-4.5"),
                           limit("weekly_scoped", 30, name="Fable"),
                           limit("weekly_scoped", 40, name="  FABLE ")]}
        # "fable" and "FABLE" are one spelling up to case and spaces (innerText-style), so it is kept.
        m = by_id(valid(claude(body)))
        self.assertEqual(list(m), ["anthropic.seven_day.model.fable"])
        self.assertEqual(m["anthropic.seven_day.model.fable"]["used_percent"], 30)

    def test_percent_tolerance(self):
        for good in (0, 100, 0.0, 99.5, 62):
            self.assertEqual(by_id(claude({"seven_day": {"utilization": good}}))
                             ["anthropic.seven_day"]["used_percent"], good)
        for bad in (-0.1, 100.01, float("nan"), float("inf"), True, False, "62", None, [62], {"v": 1}):
            with self.assertRaises(ScrapeError, msg=repr(bad)) as cm:
                claude({"seven_day": {"utilization": bad}})
            self.assertEqual(cm.exception.reason, scrape.SHAPE_CHANGED)

    def test_reset_time_tolerance(self):
        for given, want in (("2026-11-14T16:00:00+00:00", "2026-11-14T16:00:00Z"),
                            ("2026-11-14T16:00:00.123456+00:00", "2026-11-14T16:00:00Z"),
                            ("2026-11-14T11:00:00-05:00", "2026-11-14T16:00:00Z"),
                            ("2026-11-14T16:00:00Z", "2026-11-14T16:00:00Z"),
                            (None, None)):
            m = by_id(valid(claude({"seven_day": {"utilization": 5, "resets_at": given}})))
            self.assertEqual(m["anthropic.seven_day"]["resets_at"], want, given)
        m = by_id(valid(claude({"seven_day": {"utilization": 5}})))
        self.assertIsNone(m["anthropic.seven_day"]["resets_at"])  # absent: null, not a drop

    def test_unreadable_reset_drops_that_reading_only(self):
        # A reset that is given but cannot be read (no zone, prose, a number) drops its reading.
        for given in ("2026-11-14T16:00:00", "Saturday 11 AM", 1800000000, True, ""):
            body = {"five_hour": {"utilization": 9, "resets_at": "2026-11-12T17:00:00Z"},
                    "seven_day": {"utilization": 5, "resets_at": given}}
            dropped = []
            obs = valid(scrape.claude_observation(body, NOW, dropped=dropped))
            self.assertEqual(list(by_id(obs)), ["anthropic.five_hour"], given)
            self.assertEqual(dropped, ["anthropic.seven_day: " + scrape.UNREADABLE_RESET])
            del body["five_hour"]
            with self.assertRaises(ScrapeError) as cm:
                claude(body)
            self.assertEqual(cm.exception.reason, scrape.SHAPE_CHANGED)

    def test_reset_more_than_one_window_out_is_dropped_the_rest_still_go(self):
        five = lambda minutes: (NOW + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")
        body = {"limits": [limit("session", 40, resets=five(300 + 6)),            # 5 h + 6 min
                           limit("weekly_all", 60, resets=five(10080 + 6)),       # 7 d + 6 min
                           limit("weekly_scoped", 66, name="Fable", resets=five(10080 + 6)),
                           limit("weekly_scoped", 12, name="Opus", resets=five(10080 + 5))],  # edge: kept
                "five_hour": None, "seven_day": None}
        dropped = []
        obs = valid(scrape.claude_observation(body, NOW, dropped=dropped))
        self.assertEqual(list(by_id(obs)), ["anthropic.seven_day.model.opus"])
        self.assertEqual(dropped, [f"{i}: {scrape.FAR_RESET}" for i in (
            "anthropic.five_hour", "anthropic.seven_day", "anthropic.seven_day.model.fable")])
        # Nothing left: shape_changed, not expired.
        body["limits"].pop()
        with self.assertRaises(ScrapeError) as cm:
            claude(body)
        self.assertEqual(cm.exception.reason, scrape.SHAPE_CHANGED)
        self.assertIn("more than one window", cm.exception.message)

    def test_a_document_never_exceeds_the_contracts_meter_limit(self):
        body = {"seven_day": {"utilization": 1},
                "limits": [limit("weekly_scoped", i, name=f"Model {i}") for i in range(40)]}
        dropped = []
        obs = valid(scrape.claude_observation(body, NOW, dropped=dropped))
        self.assertEqual(len(obs["meters"]), 32)
        self.assertEqual(obs["meters"][0]["id"], "anthropic.seven_day")  # aggregates first
        self.assertEqual(len(dropped), 9)
        self.assertTrue(all("32-meter limit" in d for d in dropped))

    def test_ambiguous_model_name_is_named_in_dropped(self):
        dropped = []
        scrape.claude_observation({"seven_day": {"utilization": 1}, "limits": [
            limit("weekly_scoped", 10, name="Opus 4.5"), limit("weekly_scoped", 20, name="Opus-4.5")]},
            NOW, dropped=dropped)
        self.assertEqual(dropped, ["anthropic.seven_day.model.opus_4_5: model name given under 2 spellings"])

    def test_reading_past_its_reset_is_dropped(self):
        body = {"five_hour": {"utilization": 90, "resets_at": "2026-11-12T14:59:59Z"},
                "seven_day": {"utilization": 40, "resets_at": "2026-11-14T16:00:00Z"}}
        self.assertEqual(list(by_id(valid(claude(body)))), ["anthropic.seven_day"])
        body["seven_day"]["resets_at"] = NOW_S  # equal is not after
        with self.assertRaises(ScrapeError) as cm:
            claude(body)
        self.assertEqual(cm.exception.reason, scrape.EXPIRED)

    def test_not_usage_versus_shape_changed(self):
        for body in ({"type": "error", "error": {"type": "permission_error", "message": "x"}},
                     {}, [], "text", None, 42, {"account": {"email": "a@b"}}):
            with self.assertRaises(ScrapeError, msg=repr(body)) as cm:
                claude(body)
            self.assertEqual(cm.exception.reason, scrape.NOT_USAGE)
        for body in ({"limits": [], "five_hour": None, "seven_day": None}, {"limits": "x"},
                     {"seven_day": {"used": 3}}, {"five_hour": None}):
            with self.assertRaises(ScrapeError, msg=repr(body)) as cm:
                claude(body)
            self.assertEqual(cm.exception.reason, scrape.SHAPE_CHANGED)

    def test_observed_at_forms(self):
        self.assertEqual(scrape.claude_observation(CLAUDE, NOW_S)["observed_at"], NOW_S)
        tz = timezone(timedelta(hours=-5))
        self.assertEqual(scrape.claude_observation(CLAUDE, NOW.astimezone(tz))["observed_at"], NOW_S)
        for bad in (datetime(2026, 11, 12, 15), "2026-11-12 15:00:00", 1800000000):
            with self.assertRaises(ValueError):
                scrape.claude_observation(CLAUDE, bad)

    def test_source_is_validated(self):
        self.assertEqual(scrape.claude_observation(CLAUDE, NOW, source="x.y")["source"], "x.y")
        with self.assertRaises(ValueError):
            scrape.claude_observation(CLAUDE, NOW, source="Bad Source")


class CodexRecordedBody(unittest.TestCase):
    def test_weekly_value(self):
        # CodexParseUsageTest: "codex json alone yields weekly" (15), no 5h today.
        obs = valid(codex_rec(CODEX))
        self.assertEqual(obs["source"], "linux-scrape.codex")
        self.assertEqual(obs["meters"], [{"id": "openai", "used_percent": 15, "window_minutes": 10080,
                                          "resets_at": "2027-01-15T08:00:00Z"}])

    def test_full_body_with_rate_limit_is_read_the_same(self):
        body = {"plan_type": "pro", "email": "x@y", "rate_limit": CODEX}
        self.assertEqual(codex_rec(body)["meters"], codex_rec(CODEX)["meters"])

    def test_the_sanitized_reset_is_too_far_from_the_capture_date(self):
        # Seen on 2026-11-12 (the capture), 1800000000 is 64 days out: dropped, not sent.
        with self.assertRaises(ScrapeError) as cm:
            codex(CODEX)
        self.assertEqual(cm.exception.reason, scrape.SHAPE_CHANGED)


class CodexMapping(unittest.TestCase):
    def test_five_hour_window_is_named_by_length(self):
        # CodexParseUsageTest: secondary 18000 s -> 5h (40), weekly stays 15.
        rl = dict(CODEX, secondary_window=win(18000, 40, reset_at=int(CODEX_SEEN.timestamp()) + 3600))
        m = by_id(valid(codex_rec(rl)))
        self.assertEqual(m["openai.secondary"]["used_percent"], 40)
        self.assertEqual(m["openai.secondary"]["window_minutes"], 300)
        self.assertEqual(m["openai"]["used_percent"], 15)

    def test_mapping_is_by_length_not_position(self):
        # A 5-hour primary with a weekly secondary: openai.secondary and openai respectively.
        m = by_id(valid(codex({"primary_window": win(18000, 40), "secondary_window": win(604800, 70)})))
        self.assertEqual((m["openai"]["used_percent"], m["openai"]["window_minutes"]), (70, 10080))
        self.assertEqual((m["openai.secondary"]["used_percent"], m["openai.secondary"]["window_minutes"]), (40, 300))

    def test_unknown_window_length_is_never_named(self):
        # CodexParseUsageTest: 86400 s is absent; twin 604800 s is read (70).
        with self.assertRaises(ScrapeError) as cm:
            codex({"primary_window": win(86400, 70)})
        self.assertEqual(cm.exception.reason, scrape.SHAPE_CHANGED)
        self.assertEqual(codex({"primary_window": win(604800, 70)})["meters"][0]["used_percent"], 70)
        for secs in (604800.5, "604800", True, None, float("nan")):
            with self.assertRaises(ScrapeError, msg=repr(secs)):
                codex({"primary_window": win(secs, 70)})
        self.assertEqual(codex({"primary_window": win(604800.0, 70)})["meters"][0]["window_minutes"], 10080)

    def test_percent_int_or_float_and_out_of_range_dropped(self):
        # CodexParseUsageTest: 15.4 kept as is; 150 absent.
        self.assertEqual(codex({"primary_window": win(604800, 15.4)})["meters"][0]["used_percent"], 15.4)
        for bad in (150, -1, None, "15", True, float("inf")):
            with self.assertRaises(ScrapeError, msg=repr(bad)):
                codex({"primary_window": win(604800, bad)})

    def test_null_and_missing_windows(self):
        self.assertEqual(len(codex({"primary_window": None, "secondary_window": win(18000, 40)})["meters"]), 1)
        with self.assertRaises(ScrapeError) as cm:
            codex({"primary_window": None, "secondary_window": None})
        self.assertEqual(cm.exception.reason, scrape.SHAPE_CHANGED)
        # Five-hour only (weekly missing) still yields the five-hour meter.
        self.assertEqual([m["id"] for m in codex({"secondary_window": win(18000, 40)})["meters"]],
                         ["openai.secondary"])

    def test_same_length_twice_keeps_the_first_readable(self):
        m = codex({"primary_window": win(604800, 200), "secondary_window": win(604800, 30)})["meters"]
        self.assertEqual([(x["id"], x["used_percent"]) for x in m], [("openai", 30)])
        m = codex({"primary_window": win(604800, 20), "secondary_window": win(604800, 30)})["meters"]
        self.assertEqual([(x["id"], x["used_percent"]) for x in m], [("openai", 20)])

    def test_reset_tolerance(self):
        for given, want in ((NOW_TS + 86400, "2026-11-13T15:00:00Z"),
                            (NOW_TS + 86400.9, "2026-11-13T15:00:00Z"), (None, None)):
            obs = valid(codex({"primary_window": win(604800, 5, reset_at=given)}))
            self.assertEqual(obs["meters"][0]["resets_at"], want, given)
        w = win(604800, 5)
        del w["reset_at"]
        self.assertIsNone(codex({"primary_window": w})["meters"][0]["resets_at"])
        for bad in ("1800000000", True, 0, -5, 1e300, float("nan")):
            with self.assertRaises(ScrapeError, msg=repr(bad)) as cm:
                codex({"primary_window": win(604800, 5, reset_at=bad)})
            self.assertEqual(cm.exception.reason, scrape.SHAPE_CHANGED)

    def test_reset_more_than_one_window_out_is_dropped_the_rest_still_go(self):
        dropped = []
        obs = valid(codex({"primary_window": win(604800, 5, reset_at=NOW_TS + 604800 + 360),
                           "secondary_window": win(18000, 40)}, dropped=dropped))
        self.assertEqual(list(by_id(obs)), ["openai.secondary"])
        self.assertEqual(dropped, ["openai: " + scrape.FAR_RESET])
        dropped = []
        obs = valid(codex({"primary_window": win(18000, 40, reset_at=NOW_TS + 18000 + 360),
                           "secondary_window": win(604800, 5)}, dropped=dropped))
        self.assertEqual(list(by_id(obs)), ["openai"])
        self.assertEqual(dropped, ["openai.secondary: " + scrape.FAR_RESET])
        # One window + 5 minutes exactly is still inside the bound.
        self.assertEqual(len(codex({"primary_window": win(604800, 5, reset_at=NOW_TS + 604800 + 300)})["meters"]), 1)

    def test_milliseconds_for_seconds_reset_is_dropped(self):
        dropped = []
        obs = valid(codex({"primary_window": win(604800, 5, reset_at=(NOW_TS + 86400) * 1000),
                           "secondary_window": win(18000, 40)}, dropped=dropped))
        self.assertEqual(list(by_id(obs)), ["openai.secondary"])
        self.assertEqual(len(dropped), 1)
        self.assertTrue(dropped[0].startswith("openai: "))
        with self.assertRaises(ScrapeError) as cm:
            codex({"primary_window": win(604800, 5, reset_at=(NOW_TS + 86400) * 1000)})
        self.assertEqual(cm.exception.reason, scrape.SHAPE_CHANGED)

    def test_unfit_windows_are_named_in_dropped(self):
        dropped = []
        with self.assertRaises(ScrapeError):
            codex({"primary_window": win(86400, 5), "secondary_window": win(18000, 400)}, dropped=dropped)
        self.assertEqual(dropped, ["primary_window: window length is not 604800 s or 18000 s",
                                   "openai.secondary: used_percent unreadable"])

    def test_past_reset_is_dropped(self):
        past = int(NOW.timestamp()) - 60
        with self.assertRaises(ScrapeError) as cm:
            codex({"primary_window": win(604800, 5, reset_at=past)})
        self.assertEqual(cm.exception.reason, scrape.EXPIRED)

    def test_not_usage_versus_shape_changed(self):
        for body in ({"detail": "Unauthorized"}, {}, [], None, "x"):
            with self.assertRaises(ScrapeError, msg=repr(body)) as cm:
                codex(body)
            self.assertEqual(cm.exception.reason, scrape.NOT_USAGE)
        for body in ({"rate_limit": None}, {"rate_limit": "x"}, {"rate_limit": {}},
                     {"primary_window": "x"}):
            with self.assertRaises(ScrapeError, msg=repr(body)) as cm:
                codex(body)
            self.assertEqual(cm.exception.reason, scrape.SHAPE_CHANGED)


class Privacy(unittest.TestCase):
    """Every field that is not a percent, window length, reset time or model name carries a marker."""

    def assert_no_marker(self, obs):
        text = scrape.serialize(obs)
        self.assertNotIn("MARKER", text.upper())

    def test_claude(self):
        body = {
            "limits": [
                {"kind": "weekly_all", "group": "MARKER-group", "percent": 62, "severity": "MARKER-sev",
                 "resets_at": "2026-11-14T16:00:00+00:00", "scope": None, "is_active": "MARKER-active",
                 "id": "MARKER-limit-id", "MARKER-key": "MARKER-value"},
                {"kind": "weekly_scoped", "percent": 66, "resets_at": "2026-11-14T16:00:00+00:00",
                 "scope": {"model": {"id": "MARKER-model-id", "display_name": "Fable",
                                     "slug": "MARKER-slug"}, "surface": None, "org": "MARKER-org"}},
                {"kind": "weekly_scoped", "percent": 5,
                 "scope": {"model": {"display_name": "Fable2"}, "surface": "MARKER-surface"}},
                {"kind": "MARKER-kind", "percent": 1, "scope": {"model": {"display_name": "MARKER-unk"}}},
                {"kind": "weekly_all", "percent": "MARKER-percent"},
            ],
            "five_hour": {"utilization": 3, "resets_at": "MARKER-reset", "plan": "MARKER-plan"},
            "seven_day": {"utilization": 62.0, "resets_at": "2026-11-14T16:00:00+00:00",
                          "limit_dollars": "MARKER-$100", "used_dollars": 12.5,
                          "remaining_dollars": "MARKER-$", "locked_reason": "MARKER-locked"},
            "organization_uuid": "MARKER-org-uuid", "email": "marker@example.invalid",
            "plan": "MARKER-Max", "account": {"email_address": "MARKER@x"},
        }
        dropped = []
        obs = valid(scrape.claude_observation(body, NOW, dropped=dropped))
        # five_hour's reset is a marker string: unreadable, so that reading is dropped.
        self.assertEqual(sorted(by_id(obs)), ["anthropic.seven_day", "anthropic.seven_day.model.fable"])
        self.assert_no_marker(obs)
        self.assertNotIn("MARKER", " ".join(dropped).upper())
        self.assertNotIn("example.invalid", scrape.serialize(obs))
        self.assertNotIn("12.5", scrape.serialize(obs))
        # Only the contract's keys, at every level.
        self.assertEqual(set(obs), {"schema", "source", "observed_at", "meters"})
        for m in obs["meters"]:
            self.assertEqual(set(m), {"id", "used_percent", "window_minutes", "resets_at"})

    def test_codex(self):
        body = {"user_id": "MARKER-user", "account_id": "MARKER-acct", "email": "marker@example.invalid",
                "plan_type": "MARKER-plan", "credits": {"balance": "MARKER-$"},
                "rate_limit": {"allowed": "MARKER-allowed", "limit_reached": False,
                               "primary_window": dict(win(604800, 15), note="MARKER-note"),
                               "secondary_window": {"used_percent": "MARKER-pct",
                                                    "limit_window_seconds": 18000},
                               "MARKER-key": {"limit_window_seconds": 18000, "used_percent": 1}}}
        dropped = []
        obs = valid(codex(body, dropped=dropped))
        self.assertEqual(len(obs["meters"]), 1)
        self.assertNotIn("MARKER", " ".join(dropped).upper())
        self.assert_no_marker(obs)
        for m in obs["meters"]:
            self.assertEqual(set(m), {"id", "used_percent", "window_minutes", "resets_at"})

    def test_scrape_errors_do_not_echo_the_body(self):
        for fn, body in ((claude, {"limits": [], "email": "MARKER@x"}),
                         (claude, {"account": "MARKER"}),
                         (codex, {"rate_limit": "MARKER"}),
                         (codex, {"email": "MARKER"})):
            with self.assertRaises(ScrapeError) as cm:
                fn(body)
            self.assertNotIn("MARKER", str(cm.exception))


class _Handler(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        data = self.rfile.read(int(self.headers["Content-Length"]))
        self.server.got.append((self.path, self.headers.get("Content-Type"), data))
        status, body = self.server.reply
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class _UnixServer(socketserver.UnixStreamServer):
    def get_request(self):
        sock, _ = super().get_request()
        return sock, ("local", 0)  # BaseHTTPRequestHandler wants a (host, port)


class Deliver(unittest.TestCase):
    def setUp(self):
        self.obs = valid(claude(CLAUDE))

    def test_stdout(self):
        out = io.StringIO()
        self.assertEqual(scrape.deliver(self.obs, "stdout", out=out).outcome, scrape.PRINTED)
        self.assertEqual(json.loads(out.getvalue()), self.obs)
        self.assertTrue(out.getvalue().endswith("\n"))

    def test_cmd_hands_the_document_on_stdin(self):
        calls = []

        def runner(argv, data):
            calls.append((argv, data))
            return 0, b'{"accepted": ["anthropic.seven_day"], "ignored": ["anthropic.seven_day.model.fable"]}', b""

        r = scrape.deliver(self.obs, "cmd", runner=runner)
        self.assertEqual(calls[0][0], ("token-usage", "observe"))
        self.assertEqual(json.loads(calls[0][1]), self.obs)
        self.assertEqual((r.outcome, r.accepted, r.ignored),
                         (scrape.STORED, ["anthropic.seven_day"], ["anthropic.seven_day.model.fable"]))

    def cmd(self, code, out=b"", err=b""):
        return scrape.deliver(self.obs, "cmd", runner=lambda a, d: (code, out, err))

    def test_cmd_outcomes(self):
        r = self.cmd(0, b'{"accepted": [], "ignored": ["anthropic.seven_day"]}')
        self.assertEqual((r.outcome, r.accepted, r.ignored), (scrape.IGNORED, [], ["anthropic.seven_day"]))
        r = self.cmd(1, err=b"token-usage: $.meters[0].resets_at: not after the observation\n")
        self.assertEqual((r.outcome, r.reason),
                         (scrape.REJECTED, "token-usage: $.meters[0].resets_at: not after the observation"))
        r = self.cmd(75, err=b"token-usage: another scan holds the lock\n")
        self.assertEqual((r.outcome, r.reason), (scrape.BUSY, "token-usage: another scan holds the lock"))
        # The exit status decides, not the wording: exit 1 naming the lock is a rejection.
        self.assertEqual(self.cmd(1, err=b"token-usage: another scan holds the lock").outcome, scrape.REJECTED)
        self.assertEqual(self.cmd(75).outcome, scrape.BUSY)
        self.assertEqual(self.cmd(75).reason, "exit 75")
        self.assertEqual(self.cmd(1).reason, "exit 1")

    def test_cmd_outside_the_spec_is_a_delivery_error(self):
        for code, out in ((2, b""), (-9, b""), (0, b""), (0, b"stored"), (0, b'{"accepted": "x", "ignored": []}'),
                          (0, b'{"accepted": []}')):
            with self.assertRaises(ScrapeError, msg=(code, out)) as cm:
                self.cmd(code, out, b"usage: token-usage ...")
            self.assertEqual(cm.exception.reason, scrape.DELIVERY_FAILED)

    def test_cmd_default_runner_missing_binary(self):
        with mock.patch.object(scrape, "OBSERVE_ARGV", ("quotawatch-no-such-binary-xyz", "observe")):
            with self.assertRaises(ScrapeError) as cm:
                scrape.deliver(self.obs, "cmd")
        self.assertIn("not found", cm.exception.message)

    def test_cmd_default_runner_real_subprocess(self):
        # A stand-in for token-usage that checks its stdin is the observation.
        with mock.patch.object(scrape, "OBSERVE_ARGV", (sys.executable, "-c",
                               "import json,sys; d=json.load(sys.stdin); "
                               "print(json.dumps({'accepted': [m['id'] for m in d['meters']], 'ignored': []}))")):
            r = scrape.deliver(self.obs, "cmd")
        self.assertEqual((r.outcome, r.accepted), (scrape.STORED, [m["id"] for m in self.obs["meters"]]))

    def _serve(self, reply):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        path = os.path.join(tmp, "s")
        srv = _UnixServer(path, _Handler)
        srv.got, srv.reply = [], reply
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return path, srv

    def test_unix_socket_post(self):
        path, srv = self._serve((200, b'{"accepted": ["anthropic.seven_day"], "ignored": []}'))
        r = scrape.deliver(self.obs, f"unix:{path}")
        (req_path, ctype, data), = srv.got
        self.assertEqual(req_path, "/v1/observations")
        self.assertEqual(ctype, "application/json")
        self.assertEqual(json.loads(data), self.obs)
        self.assertEqual((r.outcome, r.accepted), (scrape.STORED, ["anthropic.seven_day"]))

    def test_unix_socket_outcomes(self):
        for reply, outcome, reason in (
                ((200, b'{"accepted": [], "ignored": ["anthropic.seven_day"]}'), scrape.IGNORED, None),
                ((400, b'{"error": "$.meters[0].resets_at: not after the observation"}'), scrape.REJECTED,
                 "$.meters[0].resets_at: not after the observation"),
                ((413, b'{"error": "body over 65536 bytes"}'), scrape.REJECTED, "body over 65536 bytes"),
                ((400, b"not json"), scrape.REJECTED, "not json"),
                ((503, b'{"error": "token-usage: another scan holds the lock"}'), scrape.BUSY,
                 "token-usage: another scan holds the lock"),
                ((503, b""), scrape.BUSY, "HTTP 503")):
            path, _ = self._serve(reply)
            r = scrape.deliver(self.obs, f"unix:{path}")
            self.assertEqual((r.outcome, r.reason), (outcome, reason), reply)

    def test_unix_socket_outside_the_spec(self):
        for reply in ((500, b'{"error": "boom"}'), (404, b""), (200, b"ok"), (204, b"")):
            path, _ = self._serve(reply)
            with self.assertRaises(ScrapeError, msg=reply) as cm:
                scrape.deliver(self.obs, f"unix:{path}")
            self.assertEqual(cm.exception.reason, scrape.DELIVERY_FAILED)

    def test_unix_socket_missing(self):
        with self.assertRaises(ScrapeError) as cm:
            scrape.deliver(self.obs, "unix:/nonexistent/quotawatch-test.sock")
        self.assertEqual(cm.exception.reason, scrape.DELIVERY_FAILED)

    def test_targets(self):
        self.assertEqual(scrape.parse_target("stdout"), ("stdout", None))
        self.assertEqual(scrape.parse_target("cmd"), ("cmd", None))
        self.assertEqual(scrape.parse_target("unix:/run/x.sock"), ("unix", "/run/x.sock"))
        for bad in ("unix:", "http://x", "", "STDOUT"):
            with self.assertRaises(argparse.ArgumentTypeError):
                scrape.parse_target(bad)


class FetchPureParts(unittest.TestCase):
    def test_capture_patterns(self):
        self.assertTrue(scrape.capture_path_matches("claude", "/api/organizations/abc-123/usage"))
        for p in ("/api/organizations//usage", "/api/organizations/a/b/usage",
                  "/api/organizations/a/usage/x", "/x/api/organizations/a/usage"):
            self.assertFalse(scrape.capture_path_matches("claude", p), p)
        self.assertTrue(scrape.capture_path_matches("codex", "/backend-api/wham/usage"))
        self.assertFalse(scrape.capture_path_matches("codex", "/backend-api/wham/usage/daily"))

    def test_login_url_detection(self):
        yes = ("https://claude.ai/login", "https://claude.ai/login?returnTo=%2Fsettings",
               "https://claude.ai/LOGIN", "https://chatgpt.com/auth/login",
               "https://auth.openai.com/log-in", "https://accounts.google.com/signin",
               "http://claude.ai/settings/usage", "https://claude.ai:8443/settings/usage",
               "https://chatgpt.com/oauth/callback")
        no = (None, "", "about:blank", "https://claude.ai/settings/usage", "https://claude.ai/new#settings/usage",
              "https://chatgpt.com/settings/usage", "https://claude.ai/settings/usage?login=1")
        for u in yes:
            svc = "codex" if "openai" in u or "chatgpt" in u or "google" in u else "claude"
            self.assertTrue(scrape.is_login_url(svc, u), u)
        for u in no:
            svc = "codex" if u and "chatgpt" in u else "claude"
            self.assertFalse(scrape.is_login_url(svc, u), u)

    def test_profile_dir(self):
        self.assertEqual(scrape.profile_dir("claude", {"XDG_DATA_HOME": "/d", "HOME": "/h"}),
                         "/d/quotawatch/webkit/claude")
        for env in ({"HOME": "/h"}, {"XDG_DATA_HOME": "", "HOME": "/h"}, {"XDG_DATA_HOME": "rel", "HOME": "/h"}):
            self.assertEqual(scrape.profile_dir("codex", env), "/h/.local/share/quotawatch/webkit/codex")
        with self.assertRaises(ValueError):
            scrape.profile_dir("../etc", {"HOME": "/h"})

    def test_private_dir(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        d = scrape.profile_dir("claude", {"XDG_DATA_HOME": tmp})
        os.makedirs(os.path.join(tmp, "quotawatch"), mode=0o755)
        os.chmod(os.path.join(tmp, "quotawatch"), 0o755)
        scrape.ensure_private_dir(d)
        for p in (d, os.path.dirname(d), os.path.dirname(os.path.dirname(d))):
            self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o700, p)
        scrape.ensure_private_dir(d)  # idempotent
        # A symlink in place of the profile is refused, not followed.
        d2 = scrape.profile_dir("codex", {"XDG_DATA_HOME": tmp})
        os.symlink(tmp, d2)
        with self.assertRaises(ScrapeError):
            scrape.ensure_private_dir(d2)

    def test_has_display(self):
        self.assertFalse(scrape.has_display({}))
        self.assertFalse(scrape.has_display({"DISPLAY": ""}))
        self.assertTrue(scrape.has_display({"DISPLAY": ":0"}))
        self.assertTrue(scrape.has_display({"WAYLAND_DISPLAY": "wayland-0"}))

    def test_hook_script_text(self):
        for svc in scrape.SERVICES:
            js = scrape.hook_script(svc)
            self.assertIn(json.dumps(scrape.SITES[svc]["pattern"]), js)
            self.assertIn('messageHandlers["quotawatch"]', js)
            self.assertNotIn("%(", js)
            # The hook never reads credentials or makes a request of its own.
            for word in ("cookie", "Authorization", "localStorage", "XMLHttpRequest()", "new XMLHttpRequest"):
                self.assertNotIn(word, js)
            self.assertNotIn("fetch(", js.replace("origFetch.apply", ""))

    def test_decode_body(self):
        self.assertEqual(scrape.decode_body('{"a":1}'), {"a": 1})
        with self.assertRaises(ScrapeError) as cm:
            scrape.decode_body("<html>sign in</html>")
        self.assertEqual(cm.exception.reason, scrape.NOT_USAGE)


WALL = datetime(2026, 11, 12, 15, 0, 7, tzinfo=timezone.utc)


def msg(**kw):
    return json.dumps(kw)


class Monitor(unittest.TestCase):
    def mon(self, service="claude"):
        return scrape.FetchMonitor(service, start=100.0, wall=lambda: WALL)

    def test_body_after_grace_newest_request_wins(self):
        m = self.mon()
        m.on_uri("https://claude.ai/settings/usage", 100.1)
        m.on_message(msg(n=2, status=200, body='{"v":2}'), 101.0)
        self.assertIsNone(m.poll(101.5))
        m.on_message(msg(n=1, status=200, body='{"v":1}'), 101.6)  # older, finished later
        self.assertEqual(m.poll(102.0), ('{"v":2}', WALL))

    def test_ambiguous(self):
        m = self.mon()
        m.on_message(msg(n=1, status=200, body="{}"), 101.0)
        m.on_message(msg(ambiguous=True), 101.1)
        with self.assertRaises(ScrapeError) as cm:
            m.poll(103)
        self.assertEqual(cm.exception.reason, scrape.AMBIGUOUS)

    def test_refused_request_is_logged_out(self):
        m = self.mon()
        m.on_message(msg(n=1, status=401, body=None), 101.0)
        self.assertIsNone(m.poll(101.5))
        with self.assertRaises(ScrapeError) as cm:
            m.poll(102.1)
        self.assertEqual(cm.exception.reason, scrape.LOGGED_OUT)
        # A 2xx that follows the 401 within the grace wins.
        m = self.mon()
        m.on_message(msg(n=1, status=403, body=None), 101.0)
        m.on_message(msg(n=2, status=200, body="{}"), 101.2)
        self.assertEqual(m.poll(102.3), ("{}", WALL))

    def test_login_redirect_must_settle(self):
        m = self.mon()
        m.on_uri("https://claude.ai/login", 101.0)
        self.assertIsNone(m.poll(103.0))
        m.on_uri("https://claude.ai/settings/usage", 103.5)  # passed through, came back
        self.assertIsNone(m.poll(105.0))
        m.on_uri("https://claude.ai/login", 106.0)
        m.on_uri("https://claude.ai/login?x=1", 107.0)  # still on login: timer not restarted
        with self.assertRaises(ScrapeError) as cm:
            m.poll(109.0)
        self.assertEqual(cm.exception.reason, scrape.LOGGED_OUT)

    def test_timeout(self):
        m = self.mon()
        m.on_uri("https://claude.ai/settings/usage", 101)
        self.assertIsNone(m.poll(144.9))
        with self.assertRaises(ScrapeError) as cm:
            m.poll(145.0)
        self.assertEqual(cm.exception.reason, scrape.TIMEOUT)

    def test_body_at_deadline_is_returned_even_inside_grace(self):
        m = self.mon()
        m.on_message(msg(n=1, status=200, body="{}"), 144.8)
        self.assertEqual(m.poll(145.0), ("{}", WALL))

    def test_load_failure(self):
        m = self.mon()
        m.on_load_failed("Could not resolve host")
        with self.assertRaises(ScrapeError) as cm:
            m.poll(100.5)
        self.assertEqual(cm.exception.reason, scrape.FETCH_FAILED)

    def test_malformed_messages_are_ignored(self):
        m = self.mon()
        for bad in (None, 5, "", "not json", "[]", "null", msg(n="1", status=200, body="{}"),
                    msg(n=1, status="200", body="{}"), msg(n=1, status=200, body={"a": 1}),
                    msg(n=True, status=200, body="{}"), msg(n=1, status=500, body="{}"),
                    msg(n=1, status=200, body="x" * (scrape.MAX_BODY_CHARS + 1)), msg(ambiguous="yes")):
            m.on_message(bad, 101)
        self.assertIsNone(m.best)
        self.assertFalse(m.ambiguous)
        self.assertIsNone(m.denied_at)


NODE = shutil.which("node")
FAKE_PAGE = r"""
const fs = require('fs');
const out = [];
globalThis.window = globalThis;
window.location = {href: process.argv[3], origin: new URL(process.argv[3]).origin};
window.webkit = {messageHandlers: {quotawatch: {postMessage: (m) => out.push(JSON.parse(m))}}};
function Resp(url, status, text) { this.url = url; this.status = status; this._t = text; }
Resp.prototype.clone = function () { return new Resp(this.url, this.status, this._t); };
Resp.prototype.text = function () { return Promise.resolve(this._t); };
const routes = JSON.parse(process.argv[4]);
window.fetch = function (input) {
  const r = routes[typeof input === 'string' ? input : input.url];
  return Promise.resolve(new Resp(r[0], r[1], r[2]));
};
function XHR() { this.l = []; this.responseType = ''; }
XHR.prototype.open = function (m, u) { this.u = u; };
XHR.prototype.send = function () {
  const r = routes[this.u], x = this;
  x.responseURL = r[0]; x.status = r[1]; x.responseText = r[2];
  setTimeout(() => x.l.forEach((f) => f()), 0);
};
XHR.prototype.addEventListener = function (e, f) { if (e === 'load') this.l.push(f); };
window.XMLHttpRequest = XHR;
eval(fs.readFileSync(process.argv[2], 'utf8'));
eval(fs.readFileSync(process.argv[2], 'utf8'));  // a second install is a no-op
(async () => {
  for (const [how, url] of JSON.parse(process.argv[5])) {
    if (how === 'fetch') { const r = await fetch(url); if (!r || r.status === undefined) throw 'page lost its response'; }
    else { const x = new XMLHttpRequest(); x.open('GET', url); x.send(); }
    await new Promise((r) => setTimeout(r, 5));
  }
  await new Promise((r) => setTimeout(r, 20));
  console.log(JSON.stringify(out));
})();
"""


@unittest.skipUnless(NODE, "node not installed: the hook script is checked as text only")
class HookScriptInNode(unittest.TestCase):
    """Runs hook_script in node against a fake page (fake fetch/XHR, no network)."""

    def run_page(self, service, page, routes, requests):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        hook = os.path.join(tmp, "hook.js")
        Path(hook).write_text(scrape.hook_script(service))
        driver = os.path.join(tmp, "page.js")
        Path(driver).write_text(FAKE_PAGE)
        p = subprocess.run([NODE, driver, hook, page, json.dumps(routes), json.dumps(requests)],
                           capture_output=True, text=True, timeout=30, cwd=tmp)
        self.assertEqual(p.returncode, 0, p.stderr)
        return json.loads(p.stdout)

    def test_claude_fetch_and_xhr(self):
        body = json.dumps(CLAUDE)
        u = "https://claude.ai/api/organizations/org-1/usage"
        got = self.run_page("claude", "https://claude.ai/settings/usage",
                            {u: [u, 200, body], "/api/bootstrap": ["https://claude.ai/api/bootstrap", 200, "{}"],
                             "/api/organizations/org-1/usage": [u, 200, body]},
                            [["fetch", "/api/bootstrap"], ["fetch", u], ["xhr", "/api/organizations/org-1/usage"]])
        self.assertEqual(got, [{"n": 1, "status": 200, "body": body}, {"n": 2, "status": 200, "body": body}])
        # What the hook hands over parses to the same observation.
        self.assertEqual(claude(json.loads(got[0]["body"])), claude(CLAUDE))

    def test_codex_and_status(self):
        u = "https://chatgpt.com/backend-api/wham/usage"
        got = self.run_page("codex", "https://chatgpt.com/settings/usage",
                            {u: [u, 401, '{"detail":"Unauthorized"}']}, [["fetch", u]])
        self.assertEqual(got, [{"n": 1, "status": 401, "body": None}])

    def test_cross_origin_and_redirects_are_dropped(self):
        u = "https://claude.ai/api/organizations/o/usage"
        got = self.run_page("claude", "https://claude.ai/settings/usage", {
            "https://evil.example/api/organizations/o/usage": ["https://evil.example/api/organizations/o/usage", 200, "{}"],
            u: ["https://claude.ai/login", 200, "<html>"],
            "/api/organizations/o/usage": ["", 200, "{}"],
        }, [["fetch", "https://evil.example/api/organizations/o/usage"], ["fetch", u],
            ["fetch", "/api/organizations/o/usage"]])
        self.assertEqual(got, [])

    def test_two_paths_are_ambiguous(self):
        a = "https://claude.ai/api/organizations/a/usage"
        b = "https://claude.ai/api/organizations/b/usage"
        got = self.run_page("claude", "https://claude.ai/settings/usage",
                            {a: [a, 200, "{}"], b: [b, 200, "{}"]}, [["fetch", a], ["fetch", b]])
        self.assertIn({"ambiguous": True}, got)
        m = scrape.FetchMonitor("claude", 0)
        for g in got:
            m.on_message(json.dumps(g), 1)
        with self.assertRaises(ScrapeError):
            m.poll(5)


WEBKIT_PROBE = r"""
import gi, sys
ns, ver, gtk = sys.argv[1:4]
gi.require_version("Gtk", gtk); gi.require_version(ns, ver)
from gi.repository import GObject, Gtk
W = getattr(__import__("gi.repository", fromlist=[ns]), ns)
need = ["UserContentManager", "UserScript", "WebView", "CookieManager"]
need += ["WebsiteDataManager", "WebContext"] if ns == "WebKit2" else ["NetworkSession"]
assert all(hasattr(W, n) for n in need), need
W.UserContentInjectedFrames.TOP_FRAME; W.UserScriptInjectionTime.START; W.CookiePersistentStorage.SQLITE
assert hasattr(W.UserScript, "new") and hasattr(W.CookieManager, "set_persistent_storage")
props = {p.name for p in W.WebView.list_properties()}
if ns == "WebKit2":
    assert {"web-context", "user-content-manager"} <= props
    assert {"base-data-directory", "base-cache-directory"} <= {p.name for p in W.WebsiteDataManager.list_properties()}
    assert hasattr(W.WebContext, "new_with_website_data_manager") and hasattr(Gtk, "OffscreenWindow")
    assert hasattr(W.JavascriptResult, "get_js_value")
    want = "WebKitJavascriptResult"
else:
    assert {"network-session", "user-content-manager"} <= props and hasattr(W.NetworkSession, "new")
    want = "JSCValue"
u = W.UserContentManager()  # a plain GObject: no window, no network
q = GObject.signal_query(GObject.signal_lookup("script-message-received", u.__gtype__))
assert [t.name for t in q.param_types] == [want], q.param_types
print("ok")
"""


class WebKitNames(unittest.TestCase):
    """The gi names scrape_webkit uses exist in the installed typelibs. Opens no window."""

    def probe(self, ns, ver, gtk):
        try:
            import gi
        except ImportError:
            self.skipTest("gi not installed")
        repo = gi.Repository.get_default()
        if ver not in repo.enumerate_versions(ns) or gtk not in repo.enumerate_versions("Gtk"):
            self.skipTest(f"{ns} {ver} not installed")
        env = {k: v for k, v in os.environ.items() if k not in ("DISPLAY", "WAYLAND_DISPLAY")}
        p = subprocess.run([sys.executable, "-c", WEBKIT_PROBE, ns, ver, gtk],
                           capture_output=True, text=True, timeout=60, env=env)
        self.assertEqual(p.returncode, 0, p.stderr[-2000:])
        self.assertEqual(p.stdout.strip(), "ok")

    def test_webkit2_4_1(self):
        self.probe("WebKit2", "4.1", "3.0")

    def test_webkit_6_0(self):
        self.probe("WebKit", "6.0", "4.0")

    def test_module_imports_without_gi(self):
        with mock.patch.dict(sys.modules, {"gi": None}):
            import importlib
            import quotawatch.scrape_webkit as sw
            importlib.reload(sw)
            sw._gi = None
            with self.assertRaises(ScrapeError) as cm:
                sw._load()
            self.assertEqual(cm.exception.reason, scrape.FETCH_FAILED)

    def test_fetch_without_display_fails_before_gi(self):
        from quotawatch.scrape_webkit import WebKitFetcher
        with mock.patch("quotawatch.scrape_webkit._load", side_effect=AssertionError("gi loaded")):
            for call in (WebKitFetcher(env={}).fetch, WebKitFetcher(env={}).login):
                with self.assertRaises(ScrapeError) as cm:
                    call("claude")
                self.assertEqual(cm.exception.reason, scrape.FETCH_FAILED)


class FakeFetcher(scrape.Fetcher):
    def __init__(self, result=None, error=None):
        self.result, self.error, self.calls = result, error, []

    def login(self, service):
        self.calls.append(("login", service))

    def fetch(self, service):
        self.calls.append(("fetch", service))
        if self.error:
            raise self.error
        return self.result


class CommandLine(unittest.TestCase):
    def run_main(self, argv, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", err), \
                mock.patch("sys.stdin", io.StringIO(stdin)):
            code = scrape.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_parse_recorded_bodies(self):
        f = str(ANDROID_FIXTURES / "claude_usage_api_body_2026-11-12.json")
        code, out, _ = self.run_main(["parse", "claude", f, "--observed-at", NOW_S])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), claude(CLAUDE))
        code, out, _ = self.run_main(["parse", "codex", "--observed-at", CODEX_SEEN_S], stdin=json.dumps(CODEX))
        self.assertEqual((code, json.loads(out)), (0, codex_rec(CODEX)))

    def test_parse_reports_drops_on_stderr(self):
        body = {"primary_window": win(604800, 5, reset_at=(NOW_TS + 86400) * 1000),
                "secondary_window": win(18000, 40)}
        code, out, err = self.run_main(["parse", "codex", "--observed-at", NOW_S], stdin=json.dumps(body))
        self.assertEqual(code, 0)
        self.assertEqual([m["id"] for m in json.loads(out)["meters"]], ["openai.secondary"])
        self.assertIn("dropped openai: ", err)

    def test_parse_errors(self):
        f = str(ANDROID_FIXTURES / "claude_usage_api_body_2026-11-12.json")
        code, out, err = self.run_main(["parse", "claude", f, "--observed-at", "2026-12-01T00:00:00Z"])
        self.assertEqual((code, out), (1, ""))
        self.assertIn("expired", err)
        code, _, err = self.run_main(["parse", "claude", "/nonexistent/body.json"])
        self.assertEqual(code, 2)
        code, _, err = self.run_main(["parse", "codex", "-"], stdin="<html>")
        self.assertEqual(code, 1)
        self.assertIn("not_usage", err)

    def test_module_entry_point(self):
        f = str(ANDROID_FIXTURES / "codex_wham_usage_rate_limit_2026-11-12.json")
        p = subprocess.run([sys.executable, "-m", "quotawatch.scrape", "parse", "codex", f,
                            "--observed-at", CODEX_SEEN_S], capture_output=True, text=True, cwd=DESKTOP, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout), codex_rec(CODEX))

    def test_run_and_login_with_a_fake_fetcher(self):
        fake = FakeFetcher(result=(CLAUDE, NOW))
        calls = []
        with mock.patch.object(scrape, "_default_fetcher", return_value=fake), \
                mock.patch.object(scrape, "_run", lambda a, d: (
                    calls.append(d), (0, b'{"accepted": ["anthropic.seven_day"], "ignored": []}', b""))[1]):
            code, out, _ = self.run_main(["run", "claude"])
            self.assertEqual((code, json.loads(out)), (0, claude(CLAUDE)))
            code, out, _ = self.run_main(["run", "claude", "--deliver", "cmd"])
            self.assertEqual((code, out), (0, ""))
            self.assertEqual(json.loads(calls[0]), claude(CLAUDE))
            self.assertEqual(self.run_main(["login", "codex"])[0], 0)
        self.assertEqual(fake.calls, [("fetch", "claude"), ("fetch", "claude"), ("login", "codex")])

    def test_run_exit_codes_per_outcome(self):
        fake = FakeFetcher(result=(CLAUDE, NOW))
        cases = ((0, b'{"accepted": ["anthropic.seven_day"], "ignored": []}', b"", 0, ""),
                 (0, b'{"accepted": [], "ignored": ["anthropic.seven_day"]}', b"", 0, "ignored"),
                 (1, b"", b"token-usage: $.meters[0]: bad", 5, "rejected: token-usage: $.meters[0]: bad"),
                 (75, b"", b"token-usage: another scan holds the lock", 6, "busy: token-usage: another scan"),
                 (1, b"", b"token-usage: another scan holds the lock", 5, "rejected: token-usage: another"),
                 (2, b"", b"usage: token-usage", 7, "delivery_failed"))
        for rc, so, se, want, says in cases:
            with mock.patch.object(scrape, "_default_fetcher", return_value=fake), \
                    mock.patch.object(scrape, "_run", lambda a, d, r=(rc, so, se): r):
                code, out, err = self.run_main(["run", "claude", "--deliver", "cmd"])
            self.assertEqual((code, out), (want, ""), (rc, se))
            self.assertIn(says, err)
        self.assertEqual(scrape.EXIT, {"printed": 0, "stored": 0, "ignored": 0, "rejected": 5, "busy": 6})

    def test_run_logged_out_exit_code(self):
        fake = FakeFetcher(error=ScrapeError(scrape.LOGGED_OUT, "redirected to a sign-in page"))
        with mock.patch.object(scrape, "_default_fetcher", return_value=fake):
            code, out, err = self.run_main(["run", "codex"])
        self.assertEqual((code, out), (3, ""))
        self.assertIn("logged_out", err)

    def test_bad_arguments(self):
        for argv in (["parse", "gemini", "x"], ["run", "claude", "--deliver", "tcp:1"],
                     ["parse", "claude", "--observed-at", "yesterday"]):
            with self.assertRaises(SystemExit), mock.patch("sys.stderr", io.StringIO()):
                scrape.main(argv)
        self.assertEqual(self.run_main([])[0], 2)

    def test_cli_py_streams_are_honoured(self):
        # cli.py sets args.stdin (binary), args.out (text) and args.runner before dispatch.
        parser = argparse.ArgumentParser(prog="quotawatch")
        scrape.register(parser.add_subparsers(dest="command"))
        args = parser.parse_args(["scrape", "parse", "codex", "--observed-at", CODEX_SEEN_S])
        out = io.StringIO()
        args.stdin, args.out, args.runner = io.BytesIO(json.dumps(CODEX).encode()), out, None
        with mock.patch("sys.stdin", io.StringIO("not this")), mock.patch("sys.stdout", io.StringIO()) as so:
            self.assertEqual(args.func(args), 0)
        self.assertEqual((json.loads(out.getvalue()), so.getvalue()), (codex_rec(CODEX), ""))

    def test_register_on_a_bare_parser(self):
        parser = argparse.ArgumentParser(prog="quotawatch")
        sub = parser.add_subparsers(dest="command")
        scrape.register(sub)
        a = parser.parse_args(["scrape", "parse", "claude", "body.json"])
        self.assertEqual((a.command, a.service, a.file, a.func), ("scrape", "claude", "body.json", scrape._cmd_parse))
        a = parser.parse_args(["scrape", "run", "codex", "--deliver", "unix:/run/q.sock"])
        self.assertEqual((a.func, a.deliver), (scrape._cmd_run, ("unix", "/run/q.sock")))
        a = parser.parse_args(["scrape", "login", "claude"])
        self.assertIs(a.func, scrape._cmd_login)
        a = parser.parse_args(["scrape"])
        with mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(a.func(a), 2)


if __name__ == "__main__":
    unittest.main()

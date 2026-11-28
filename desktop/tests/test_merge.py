import copy
import unittest
from datetime import timedelta

from helpers import A, B, NULLS, at, fixture, meter, with_meters
from quotawatch import contract
from quotawatch.merge import format_time, merge, reage

VIEW_ONLY = ("host", "burn_host", "stale")


def by_id(view):
    return {m["id"]: m for m in view["meters"]}


class TestMerge(unittest.TestCase):
    def setUp(self):
        self.a, self.b = fixture(A), fixture(B)
        self.now = at("2026-11-28T08:00:30Z")

    def test_freshest_meter_wins_and_names_its_host(self):
        for order in ([self.a, self.b], [self.b, self.a]):
            m = by_id(merge(order, [], self.now))
            self.assertEqual((m["anthropic.seven_day"]["used_percent"], m["anthropic.seven_day"]["host"]),
                             (63.0, "agenthost-b"))
            self.assertEqual((m["openai"]["used_percent"], m["openai"]["host"]), (15.0, "agenthost-a"))
            self.assertEqual(m["anthropic.five_hour"]["host"], "agenthost-a")
        self.assertEqual([x["id"] for x in merge([self.b, self.a], [], self.now)["meters"]],
                         sorted(by_id(merge([self.a, self.b], [], self.now))))

    def test_seats_projects_incidents_concatenated_with_host(self):
        v = merge([self.a, self.b], [], self.now)
        self.assertEqual(len(v["seats"]), 6)
        self.assertEqual(len(v["projects"]), 5)
        self.assertEqual(len(v["incidents"]), 3)
        self.assertEqual({s["host"] for s in v["seats"]}, {"agenthost-a", "agenthost-b"})
        cached = [s["cached_per_hour"] for s in v["seats"]]
        self.assertEqual(cached, sorted(cached, reverse=True))
        api = [s for s in v["seats"] if s["project"] == "api"][0]
        self.assertEqual(api["cached_share"], 1.0)  # per host, not re-normalised
        self.assertEqual(v["cached_share_scope"], "host")

    def test_failed_host_is_reported(self):
        v = merge([self.a], [("ssh:agenthost-b", "exit 255: no route")], self.now)
        self.assertEqual(v["failed"], [{"source": "ssh:agenthost-b", "reason": "exit 255: no route"}])
        self.assertEqual([h["host"] for h in v["hosts"]], ["agenthost-a"])
        empty = merge([], [("local", "timed out after 20s")], self.now)
        self.assertEqual((empty["meters"], empty["hosts"], len(empty["failed"])), ([], [], 1))

    def test_ages_recomputed_against_now(self):
        later = at("2026-11-28T09:00:00Z")
        v = merge([self.a, self.b], [], later)
        m = by_id(v)
        self.assertEqual(m["anthropic.five_hour"]["age_seconds"], 3 * 60 + 3600)
        self.assertEqual(m["anthropic.five_hour"]["seconds_to_reset"], 3600)
        self.assertAlmostEqual(m["anthropic.five_hour"]["allowance_pct_per_hour"], 9.0)
        hosts = {h["host"]: h for h in v["hosts"]}
        self.assertEqual(hosts["agenthost-a"]["store_age_seconds"], 4 + 3600)
        self.assertEqual(hosts["agenthost-b"]["store_age_seconds"], 2700 + 3570)
        self.assertTrue(hosts["agenthost-a"]["store_stale"])
        self.assertEqual(v["now"], "2026-11-28T09:00:00Z")

    def test_meter_expires_between_generation_and_render(self):
        m = by_id(merge([self.a], [], at("2026-11-28T10:00:01Z")))["anthropic.five_hour"]
        self.assertTrue(m["expired"])
        self.assertIsNone(m["used_percent"])
        self.assertIsNone(m["seconds_to_reset"])
        self.assertIsNone(m["allowance_pct_per_hour"])
        # the reaged meter still satisfies the contract's meter rules
        contract._check(m, "$", contract.METER)

    def test_reage_is_idempotent(self):
        v = merge([self.a, self.b], [], self.now)
        t = at("2026-11-28T12:00:00Z")
        self.assertEqual(reage(reage(v, t), t), reage(v, t))
        self.assertEqual(reage(v, self.now), v)

    def test_same_host_twice_keeps_the_later_generation(self):
        older = dict(self.a, generated_at="2026-11-28T07:00:00Z", seats=[])
        v = merge([older, self.a], [], self.now)
        self.assertEqual(len(v["hosts"]), 1)
        self.assertEqual(len(v["seats"]), len(self.a["seats"]))

    def test_unknown_store_age_is_stale(self):
        h = merge([fixture(NULLS)], [], self.now)["hosts"][0]
        self.assertIsNone(h["store_age_seconds"])
        self.assertTrue(h["store_stale"])


    def test_tie_on_observed_at_takes_higher_percent(self):
        five = self.a["meters"][0]
        low = with_meters(dict(self.b, host="low"), [meter(five, used_percent=80.0, age_seconds=210, seconds_to_reset=7170)])
        high = with_meters(dict(self.b, host="high"), [meter(five, used_percent=93.0, age_seconds=210, seconds_to_reset=7170)])
        for order in ([low, high], [high, low]):
            m = by_id(merge(order, [], self.now))["anthropic.five_hour"]
            self.assertEqual((m["used_percent"], m["host"]), (93.0, "high"))

    def two(self, name_a, ma, name_b, mb):
        return (with_meters(dict(self.b, host=name_a), [ma]), with_meters(dict(self.b, host=name_b), [mb]))

    def winner(self, snaps, mid="anthropic.five_hour"):
        results = {(by_id(merge(order, [], self.now))[mid]["host"]) for order in (snaps, snaps[::-1])}
        self.assertEqual(len(results), 1, "winner depends on source order")
        return results.pop()

    def test_tie_live_beats_expired_before_percent(self):
        five = self.a["meters"][0]
        expired = meter(five, used_percent=99.0, resets_at="2026-11-28T08:00:10Z")
        live = meter(five, used_percent=50.0)
        self.assertEqual(self.winner(self.two("x", expired, "y", live)), "y")

    def test_tie_later_reset_then_first_host_name(self):
        five = self.a["meters"][0]
        early = meter(five, resets_at="2026-11-28T09:59:00Z")
        self.assertEqual(self.winner(self.two("x", early, "y", five)), "y")
        self.assertEqual(self.winner(self.two("zeta", five, "alpha", five)), "alpha")

    def test_borrowed_burn_verdict_recomputed_for_the_winner(self):
        # a measured 0.387 %/h at 62%: 38/0.387 h exceeds a's time to reset, so a says False.
        # b's newer 63% reading with the same burn reaches 100% before the reset: True.
        a = with_meters(self.a, [dict(m, burn_pct_per_hour=0.387) if m["id"] == "anthropic.seven_day" else m
                                 for m in self.a["meters"]])
        self.assertFalse(by_id(merge([a], [], self.now))["anthropic.seven_day"]["exhausts_before_reset"])
        m = by_id(merge([a, self.b], [], self.now))["anthropic.seven_day"]
        self.assertEqual((m["host"], m["burn_host"], m["burn_pct_per_hour"], m["exhausts_before_reset"]),
                         ("agenthost-b", "agenthost-a", 0.387, True))

    def test_three_hosts_donor_skips_the_middle_reading_without_burn(self):
        week = self.a["meters"][1]  # anthropic.seven_day, burn 0.3, observed 07:57
        winner = meter(week, used_percent=64.0, observed_at="2026-11-28T07:59:00Z", burn_pct_per_hour=None)
        middle = meter(week, used_percent=63.0, observed_at="2026-11-28T07:58:00Z", burn_pct_per_hour=None)
        oldest = meter(week, used_percent=62.0, burn_pct_per_hour=0.25)
        snaps = [with_meters(dict(self.b, host=h), [m])
                 for h, m in (("h1", winner), ("h2", middle), ("h3", oldest))]
        for order in (snaps, snaps[::-1], [snaps[1], snaps[0], snaps[2]]):
            m = by_id(merge(order, [], self.now))["anthropic.seven_day"]
            self.assertEqual((m["host"], m["burn_host"], m["burn_pct_per_hour"]), ("h1", "h3", 0.25))

    def test_stale_reading_is_not_a_burn_donor(self):
        week = self.a["meters"][1]
        fresh = meter(week, used_percent=63.0, observed_at="2026-11-28T07:59:00Z", burn_pct_per_hour=None)
        old = meter(week, used_percent=55.0, observed_at="2026-11-28T01:00:00Z", burn_pct_per_hour=0.3)
        snaps = [with_meters(dict(self.b, host="new"), [fresh]), with_meters(dict(self.b, host="old"), [old])]
        m = by_id(merge(snaps, [], self.now))["anthropic.seven_day"]  # old is 7 h 0 m 30 s old
        self.assertEqual((m["host"], m["burn_pct_per_hour"], m["burn_host"], m["exhausts_before_reset"]),
                         ("new", None, None, None))
        # five hours old it would still be eligible
        old5 = meter(old, observed_at="2026-11-28T03:00:00Z")
        snaps[1] = with_meters(dict(self.b, host="old"), [old5])
        self.assertEqual(by_id(merge(snaps, [], self.now))["anthropic.seven_day"]["burn_host"], "old")

    def test_host_tie_by_code_point(self):
        five = self.a["meters"][0]
        # 'B' (66) sorts before 'a' (97) by code point, though not case-insensitively
        self.assertEqual(self.winner(self.two("a-host", five, "B-host", five)), "B-host")

    # --- council round 1: decided again at render time
    def test_donor_going_stale_between_merge_and_render(self):
        week = self.a["meters"][1]
        winner = meter(week, used_percent=63.0, observed_at="2026-11-28T07:59:00Z", burn_pct_per_hour=None)
        donor = meter(week, used_percent=60.0, observed_at="2026-11-28T02:30:00Z", burn_pct_per_hour=0.3)
        view = merge([with_meters(dict(self.b, host="new"), [winner]),
                      with_meters(dict(self.b, host="old"), [donor])], [], self.now)
        self.assertEqual(by_id(view)["anthropic.seven_day"]["burn_host"], "old")  # 5 h 30 m old
        later = by_id(reage(view, at("2026-11-28T08:45:00Z")))["anthropic.seven_day"]  # 6 h 15 m old
        self.assertEqual((later["host"], later["burn_pct_per_hour"], later["burn_host"],
                          later["exhausts_before_reset"]), ("new", None, None, None))

    def test_tied_winner_expiring_before_render(self):
        five = self.a["meters"][0]  # observed 07:57
        soon = meter(five, used_percent=90.0, resets_at="2026-11-28T08:30:00Z")
        late = meter(five, used_percent=50.0)  # resets 10:00
        view = merge([with_meters(dict(self.b, host="x"), [soon]),
                      with_meters(dict(self.b, host="y"), [late])], [], self.now)
        self.assertEqual(by_id(view)["anthropic.five_hour"]["used_percent"], 90.0)
        m = by_id(reage(view, at("2026-11-28T08:31:00Z")))["anthropic.five_hour"]
        self.assertEqual((m["host"], m["used_percent"], m["expired"]), ("y", 50.0, False))

    def test_skew_cutoff_uses_the_unrounded_difference(self):
        week = self.a["meters"][1]
        ahead = with_meters(dict(self.b, generated_at="2026-11-28T08:10:00Z"),
                            [meter(week, used_percent=10.0, observed_at="2026-11-28T08:09:00Z",
                                   burn_pct_per_hour=None)])
        now = at("2026-11-28T08:09:00Z") - timedelta(seconds=300, milliseconds=400)  # 300.4 s ahead
        v = merge([self.a, ahead], [], now)
        self.assertEqual(by_id(v)["anthropic.seven_day"]["host"], "agenthost-a")
        self.assertEqual(v["dropped"], [{"host": "agenthost-b", "id": "anthropic.seven_day",
                                         "provider": "anthropic"}])
        now = at("2026-11-28T08:09:00Z") - timedelta(seconds=299, milliseconds=600)
        self.assertEqual(by_id(merge([self.a, ahead], [], now))["anthropic.seven_day"]["host"], "agenthost-b")

    def test_same_window_compares_instants_not_strings(self):
        week = self.a["meters"][1]
        winner = meter(week, used_percent=63.0, observed_at="2026-11-28T07:59:00Z",
                       resets_at="2026-12-02T10:00:00.000Z", burn_pct_per_hour=None)
        donor = meter(week, used_percent=62.0, burn_pct_per_hour=0.3)  # resets_at ...10:00:00Z
        m = by_id(merge([with_meters(dict(self.b, host="new"), [winner]),
                         with_meters(dict(self.b, host="old"), [donor])], [], self.now))["anthropic.seven_day"]
        self.assertEqual(m["burn_host"], "old")

    def test_same_host_equal_generation_does_not_depend_on_order(self):
        one = with_meters(self.b, [meter(self.b["meters"][0], used_percent=40.0)])
        two = with_meters(self.b, [meter(self.b["meters"][0], used_percent=70.0)])
        results = {by_id(merge(order, [], self.now))["anthropic.seven_day"]["used_percent"]
                   for order in ([one, two], [two, one])}
        self.assertEqual(len(results), 1)

    def test_reading_from_the_future_is_not_eligible_and_is_reported(self):
        # host b's clock runs 400 s ahead: its weekly reading must not mask host a's
        week = self.a["meters"][1]
        skewed = copy.deepcopy(self.b)
        skewed["generated_at"] = "2026-11-28T08:07:00Z"
        skewed = with_meters(skewed, [meter(week, used_percent=10.0, observed_at="2026-11-28T08:07:10Z",
                                            burn_pct_per_hour=None)])
        v = merge([self.a, skewed], [], at("2026-11-28T08:00:30Z"))
        m = by_id(v)["anthropic.seven_day"]
        self.assertEqual((m["used_percent"], m["host"]), (62.0, "agenthost-a"))
        errors = {h["host"]: h["errors"] for h in v["hosts"]}["agenthost-b"]
        self.assertEqual(errors["meters.anthropic.seven_day"],
                         "observed 400s ahead of this frontend's clock; not used")
        # within the 300 s tolerance it is eligible and, being newest, wins
        v = merge([self.a, skewed], [], at("2026-11-28T08:02:20Z"))
        self.assertEqual(by_id(v)["anthropic.seven_day"]["host"], "agenthost-b")

    def test_burn_borrowed_from_same_window_and_named(self):
        m = by_id(merge([self.a, self.b], [], self.now))["anthropic.seven_day"]
        # b's reading is newer but has no burn; a measured the same window (same resets_at)
        self.assertEqual((m["host"], m["used_percent"]), ("agenthost-b", 63.0))
        self.assertEqual((m["burn_pct_per_hour"], m["exhausts_before_reset"], m["burn_host"]),
                         (0.3, False, "agenthost-a"))
        five = by_id(merge([self.a, self.b], [], self.now))["anthropic.five_hour"]
        self.assertEqual(five["burn_host"], "agenthost-a")  # its own measurement
        self.assertIsNone(by_id(merge([self.a, self.b], [], self.now))["openai"]["burn_host"])

    def test_burn_not_borrowed_across_windows(self):
        b = copy.deepcopy(self.b)
        week = b["meters"][0]
        week.update(resets_at="2026-12-02T11:00:00Z", seconds_to_reset=week["seconds_to_reset"] + 3600)
        m = by_id(merge([self.a, contract.validate_snapshot(b)], [], self.now))["anthropic.seven_day"]
        self.assertEqual((m["host"], m["burn_pct_per_hour"], m["burn_host"]), ("agenthost-b", None, None))

    def test_reaged_meters_satisfy_the_contract_at_every_time(self):
        cases = [[fixture(A)], [fixture(B)], [fixture(NULLS)], [fixture(A), fixture(B)]]
        for snaps in cases:
            base = max(at(s["generated_at"]) for s in snaps)
            resets = {at(m["resets_at"]) for s in snaps for m in s["meters"] if m["resets_at"]}
            times = sorted({base, base + timedelta(hours=1), base + timedelta(days=8)}
                           | {r + d for r in resets for d in (timedelta(seconds=-1), timedelta(0),
                                                              timedelta(seconds=1))
                              if r + d >= base})
            view = merge(snaps, [], base)
            for t in times:
                doc = copy.deepcopy(snaps[0])
                doc["generated_at"] = format_time(t)
                doc["meters"] = [{k: v for k, v in m.items() if k not in VIEW_ONLY}
                                 for m in reage(view, t)["meters"]]
                with self.subTest(hosts=[s["host"] for s in snaps], at=format_time(t)):
                    contract.validate_snapshot(doc, strict=True)
                    for m in reage(view, t)["meters"]:
                        self.assertEqual(m["stale"], contract.is_stale(at(m["observed_at"]), t))
                        if m["expired"] or m["resets_at"] is None:
                            self.assertIsNone(m["allowance_pct_per_hour"])
                        else:
                            left = (at(m["resets_at"]) - t).total_seconds()
                            self.assertAlmostEqual(m["allowance_pct_per_hour"], contract.allowance(
                                m["used_percent"], left, m["window_minutes"]), places=3)
                        if not m["expired"]:
                            self.assertEqual(m["exhausts_before_reset"], contract.exhausts(
                                m["used_percent"], m["burn_pct_per_hour"], at(m["observed_at"]),
                                at(m["resets_at"]) if m["resets_at"] else None))


if __name__ == "__main__":
    unittest.main()

import unittest

from helpers import A, B, NULLS, at, fixture
from quotawatch import contract
from quotawatch.merge import merge, reage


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
        goals = [s for s in v["seats"] if s["project"] == "goals"][0]
        self.assertEqual(goals["cached_share"], 1.0)  # per host, not re-normalised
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


if __name__ == "__main__":
    unittest.main()

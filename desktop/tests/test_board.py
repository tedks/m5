import unittest

from helpers import A, B, NULLS, at, fixture
from quotawatch import board
from quotawatch.merge import merge

NOW = at("2026-11-28T08:00:00Z")


def line(text, start):
    hits = [l for l in text.splitlines() if l.startswith(start)]
    if not hits:
        raise AssertionError(f"no line starting {start!r} in:\n{text}")
    return hits[0]


class TestBoard(unittest.TestCase):
    def setUp(self):
        self.a = fixture(A)
        self.text = board.render(merge([self.a], [], NOW), NOW)

    def test_header(self):
        self.assertEqual(self.text.splitlines()[0],
                         "agenthost-a · store 4s old · prefer openai (Anthropic is gated; OpenAI remains available)")

    def test_meter_rows(self):
        self.assertEqual(line(self.text, "METER"), "METER            USED  LEFT/h  BURN/h   RESETS   SEEN")
        self.assertEqual(line(self.text, "Claude 5h"),
                         "Claude 5h         91%     4.5     7.0    2h00m     3m   ! exhausts before reset")
        self.assertEqual(line(self.text, "Claude wk  "),
                         "Claude wk         62%     0.4     0.3    4d02h     3m")
        self.assertEqual(line(self.text, "Codex wk"), "Codex wk          15%     0.6       –    5d18h    41m")
        self.assertTrue(line(self.text, "Codex 5h").endswith("expired  stale"))

    def test_projects_and_seats(self):
        lines = self.text.splitlines()
        i = lines.index(line(self.text, "chaos "))
        self.assertIn("anthropic", lines[i])
        self.assertIn("71.2M", lines[i])
        self.assertTrue(lines[i].endswith("64%"))
        seat = lines[i + 1]
        for part in ("  speech-lane-a ", "%212", "opus-5-5", "310", "58.0M", "190k", "52%", "! turns cached"):
            self.assertIn(part, seat)
        self.assertIn("speech-lane-a/agent-a1", lines[i + 2])
        self.assertTrue(line(self.text, "  dev-env-refresh").endswith("(idle)"))

    def test_recovered_incident_in_last_24h(self):
        self.assertIn("recovered 8h40m ago", line(self.text, "  context"))
        later = at("2026-11-29T00:00:00Z")
        self.assertNotIn("recovered", board.render(merge([self.a], [], later), later))

    def test_no_colour_unless_asked(self):
        self.assertNotIn("\x1b", self.text)
        coloured = board.render(merge([self.a], [], NOW), NOW, color=True)
        self.assertIn("\x1b[31mClaude 5h", coloured)
        self.assertIn("\x1b[2m  dev-env-refresh", coloured)

    def test_merged_names_hosts_and_failures(self):
        v = merge([self.a, fixture(B)], [("ssh:agenthost-c", "timed out after 20s")], NOW)
        text = board.render(v, NOW)
        self.assertIn("agenthost-b · store 45m old (not rescanned) · posture unavailable", text)
        self.assertIn("  error posture: anthropic.five_hour quota meter unavailable", text)
        self.assertIn("ssh:agenthost-c · FAILED: timed out after 20s", text)
        self.assertTrue(line(text, "Claude wk  ").endswith("via agenthost-b"))
        self.assertTrue(line(text, "goals@agenthost-b"))

    def test_null_heavy_snapshot(self):
        text = board.render(merge([fixture(NULLS)], [], NOW), NOW)
        self.assertIn("nullhost · store age unknown (not rescanned) · posture unavailable", text)
        self.assertIn("  error seats: partial", text)
        self.assertTrue(line(text, "Actions").startswith("Actions           40%       –       –        –  1h00m"))
        self.assertIn("(unlisted)", text)  # a seat whose project is not listed is still shown
        self.assertIn("  broad    ?", text)  # open incident with no session or project

    def test_all_failed(self):
        text = board.render(merge([], [("local", "exit 127: token-usage: not found")], NOW), NOW)
        self.assertEqual(text, "local · FAILED: exit 127: token-usage: not found")
        self.assertEqual(board.render(merge([], [], NOW), NOW), "no sources")

    def test_narrow_width(self):
        for width in (40, 12, 1, 0):
            for snaps in ([self.a], [fixture(NULLS)]):
                text = board.render(merge(snaps, [], NOW), NOW, width=width)
                self.assertTrue(all(len(l) <= max(1, width) for l in text.splitlines()), width)

    def test_humanise(self):
        self.assertEqual([board.human(n) for n in (None, 0, 950, 190000, 58000000, 2.5e9)],
                         ["–", "0", "950", "190k", "58.0M", "2.5G"])


if __name__ == "__main__":
    unittest.main()

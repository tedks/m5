import copy
import unittest

from helpers import A, B, NULLS, at, fixture, with_meters
from quotawatch import board, contract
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

    def test_header_totals(self):
        self.assertEqual(self.text.splitlines()[1],
                         "  anthropic 4/4 live, 111.5M cached/h · openai 0/1 live, 22.0M cached/h")
        merged = board.render(merge([self.a, fixture(B)], [], NOW), NOW).splitlines()
        self.assertEqual(merged[3], "  anthropic 1/1 live, 18.0M cached/h")  # under agenthost-b

    def test_header(self):
        self.assertEqual(self.text.splitlines()[0],
                         "agenthost-a · last scan 4s ago · prefer openai (Anthropic is gated; OpenAI remains available)"
                         " · gated anthropic")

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
        i = lines.index(line(self.text, "webapp "))
        self.assertIn("anthropic", lines[i])
        self.assertIn("71.2M", lines[i])
        self.assertTrue(lines[i].endswith("64%"))
        seat = lines[i + 1]
        for part in ("  lane-a ", "%212", "opus-5-5", "310", "58.0M", "190k", "52%", "! turns cached"):
            self.assertIn(part, seat)
        self.assertTrue(lines[i + 2].startswith("    agent-a1b2      "))  # under its parent
        self.assertTrue(line(self.text, "  env ").endswith("(idle)"))

    def test_recovered_incident_in_last_24h(self):
        self.assertIn("recovered 8h40m ago", line(self.text, "  context"))
        later = at("2026-11-29T00:00:00Z")
        self.assertNotIn("recovered", board.render(merge([self.a], [], later), later))

    def test_no_colour_unless_asked(self):
        self.assertNotIn("\x1b", self.text)
        coloured = board.render(merge([self.a], [], NOW), NOW, color=True)
        self.assertIn("\x1b[31mClaude 5h", coloured)
        self.assertIn("\x1b[2m  env ", coloured)

    def test_merged_names_hosts_and_failures(self):
        v = merge([self.a, fixture(B)], [("ssh:agenthost-c", "timed out after 20s")], NOW)
        text = board.render(v, NOW, width=200)
        self.assertIn("agenthost-b · last scan 45m ago (read without scanning) · "
                      "posture unavailable: anthropic.five_hour quota meter unavailable", text)
        self.assertIn("ssh:agenthost-c · FAILED: timed out after 20s", text)
        self.assertTrue(line(text, "Claude wk  ").endswith("via agenthost-b"))
        self.assertTrue(line(text, "api@agenthost-b"))

    def test_burn_host_shown_when_borrowed(self):
        text = board.render(merge([self.a, fixture(B)], [], NOW), NOW, width=200)
        self.assertEqual(line(text, "Claude wk  "),
                         "Claude wk         63%     0.4     0.3    4d02h    30s   "
                         "burn from agenthost-a  via agenthost-b")
        self.assertNotIn("burn from", line(text, "Claude 5h"))

    def test_posture_shows_provider_reason_gated_only(self):
        snap = copy.deepcopy(self.a)
        snap["posture"]["gated"] = {"openai": False, "anthropic": False}
        text = board.render(merge([contract.validate_snapshot(snap)], [], NOW), NOW, width=300)
        header = text.splitlines()[0]
        self.assertTrue(header.endswith("prefer openai (Anthropic is gated; OpenAI remains available)"))
        for evidence in ("0.616", "scores", "staleness", "newest"):
            self.assertNotIn(evidence, text)

    def test_posture_stale_evidence(self):
        snap = copy.deepcopy(self.a)
        snap["posture"]["staleness"]["stale"] = True
        header = board.render(merge([contract.validate_snapshot(snap)], [], NOW), NOW, width=300).splitlines()[0]
        self.assertTrue(header.endswith("· gated anthropic (stale evidence)"), header)
        self.assertNotIn("stale evidence", self.text)

    def test_allowance_floor_marked(self):
        # 43% left with 7.1 h to go on a weekly window: the floor is 5% of 168 h = 8.4 h
        meters = [dict(m, used_percent=57.0, resets_at="2026-11-28T15:06:00Z")
                  if m["id"] == "anthropic.seven_day" else m for m in self.a["meters"]]
        text = board.render(merge([with_meters(self.a, meters)], [], NOW), NOW, width=200)
        self.assertEqual(line(text, "Claude wk  "), "Claude wk         57%    5.1*     0.3    7h06m     3m")
        self.assertIn("* allowance floored: 43% left over 7.1h (6.1/h), Claude wk", text)
        lines = text.splitlines()
        self.assertEqual(lines.index("* allowance floored: 43% left over 7.1h (6.1/h), Claude wk"),
                         lines.index(line(text, "Codex 5h")) + 1)  # right after the meter table
        self.assertNotIn("*", line(text, "Claude 5h"))  # 2 h left of 5 h: above its 15 min floor
        self.assertNotIn("floored", self.text)

    def test_null_heavy_snapshot(self):
        text = board.render(merge([fixture(NULLS)], [], NOW), NOW)
        self.assertIn("nullhost · never scanned (read without scanning) · "
                      "posture unavailable: token-usage posture failed", text)
        self.assertIn("  seats unavailable: partial", text)
        self.assertTrue(line(text, "Actions").startswith("Actions           40%       –       –        –  1h00m"))
        self.assertIn("(unlisted)", text)  # a seat whose project is not listed is still shown
        self.assertIn("  broad    ?", text)  # open incident with no session or project

    def test_failed_parts_shown_in_their_section(self):
        snap = copy.deepcopy(self.a)
        snap.update(seats=[], projects=[], incidents=[], errors={
            "meters.anthropic": "transcripts unreadable", "meters.burn": "no calibration history",
            "seats": "scan failed", "incidents": "tripwire state unreadable", "store": "scan failed"})
        text = board.render(merge([contract.validate_snapshot(snap)], [], NOW), NOW).splitlines()
        meters_end = text.index("PROJECT/SEAT              PANE  MODEL        TURNS/h CACHED/h   CTX SHARE")
        self.assertEqual(text[meters_end - 2:meters_end],
                         ["  meters.anthropic unavailable: transcripts unreadable",
                          "  meters.burn unavailable: no calibration history"])
        self.assertEqual(text[meters_end + 1], "  seats unavailable: scan failed")
        self.assertEqual(text[-2:], ["INCIDENTS", "  incidents unavailable: tripwire state unreadable"])
        self.assertEqual(text[1], "  store unavailable: scan failed")  # no section of its own: under the header

    def test_seat_names(self):
        def name(project, worktree, session="s"):
            return board._seat_name({"project": project, "worktree": worktree, "session": session})
        self.assertEqual([name("webapp", "webapp-lane-a"), name("device", "device-env"),
                          name("device", "device"), name("infra", "master"), name("api", "main"),
                          name("api", "api-"), name("api", ""), name("webapp", "webapp-x", "p/agent-1")],
                         ["lane-a", "env", "device", "master", "main", "api-", "?", "x/agent-1"])

    def test_failed_seats_not_rendered_as_empty(self):
        snap = copy.deepcopy(self.a)
        snap.update(seats=[], projects=[], errors={"seats": "transcript scan failed"})
        text = board.render(merge([contract.validate_snapshot(snap)], [], NOW), NOW)
        self.assertIn("PROJECT/SEAT", text)
        self.assertIn("  seats unavailable: transcript scan failed", text)

    def test_used_rounds_half_up(self):
        meters = [dict(m, used_percent=90.5) if m["id"] == "anthropic.five_hour" else m
                  for m in self.a["meters"]]
        text = board.render(merge([with_meters(self.a, meters)], [], NOW), NOW)
        self.assertIn("Claude 5h         91%", text)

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

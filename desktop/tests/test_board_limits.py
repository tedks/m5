"""Board limits on a large host: a generated 150-seat snapshot, sub-agents, filters."""
import contextlib
import copy
import io
import unittest

from helpers import A, at, fixture
from quotawatch import board, cli, contract
from quotawatch.merge import merge

NOW = at("2026-11-28T08:00:00Z")
PROJECTS, PARENTS, KIDS = 15, 6, 4  # 15 projects x (6 parent seats + 4 sub-agents of the first) = 150


def big():
    """15 anthropic projects, each with 6 seats and 4 sub-agents under its first
    seat, cached tokens falling with project and seat rank. Two seats carry open
    incidents where the limits would otherwise hide them: the last parent of
    project p13 (beyond the 12-project limit) and the last sub-agent of p02."""
    a = fixture(A)
    seat0, proj0 = a["seats"][0], a["projects"][0]
    seats, projects = [], []
    for p in range(PROJECTS):
        name = f"p{p:02d}"
        mine = []
        for k in range(PARENTS):
            mine.append(dict(copy.deepcopy(seat0), session=f"{name}-s{k}", project=name,
                             worktree=f"{name}-lane-{k}", pane=f"%{p * 100 + k}",
                             live=k % 2 == 0, cached_per_hour=10_000_000 * (PROJECTS - p) + 100_000 * (9 - k),
                             incidents=["turns"] if (p, k) == (13, PARENTS - 1) else []))
        for j in range(KIDS):
            mine.append(dict(copy.deepcopy(seat0), session=f"{name}-s0/agent-{j}", project=name,
                             worktree=f"{name}-lane-0", pane=None, live=j % 2 == 0,
                             cached_per_hour=10_000_000 * (PROJECTS - p) + 1_000 * (9 - j),
                             incidents=["context"] if (p, j) == (2, KIDS - 1) else []))
        seats += mine
        projects.append(dict(copy.deepcopy(proj0), project=name, seats=len(mine),
                             live_seats=sum(s["live"] for s in mine),
                             cached_per_hour=sum(s["cached_per_hour"] for s in mine)))
    snap = dict(copy.deepcopy(a), seats=seats, projects=projects, incidents=[])
    return contract.validate_snapshot(snap, strict=True)


class TestLargeHost(unittest.TestCase):
    def setUp(self):
        self.snap = big()
        self.view = merge([self.snap], [], NOW)
        self.text = board.render(self.view, NOW, width=200)
        self.lines = self.text.splitlines()

    def test_generated_snapshot_is_the_size_asked(self):
        self.assertEqual(len(self.snap["seats"]), 150)

    def test_line_count_bound(self):
        # 2 header + 7 meter table + 1 projects header = 10
        # + 12 projects x (row + 3 seats + 3 sub-agents + "more") = 96
        # + 1 for p02's fourth sub-agent (open incident)
        # + p13, kept for its incident: row, 3 seats + lane-5, 3 sub-agents, "more" = 9
        # + "… 2 more projects" = 117
        self.assertEqual(len(self.lines), 117)
        self.assertLess(len(self.lines), len(self.snap["seats"]))
        everything = board.render(self.view, NOW, width=200, seats=0, projects=0).splitlines()
        self.assertEqual(len(everything), 2 + 7 + 1 + PROJECTS * (1 + PARENTS + KIDS))

    def test_more_lines(self):
        p00 = self.lines.index(next(l for l in self.lines if l.startswith("p00 ")))
        self.assertEqual(self.lines[p00 + 1].split()[0], "lane-0")
        self.assertEqual([l.split()[0] for l in self.lines[p00 + 2:p00 + 5]], ["agent-0", "agent-1", "agent-2"])
        self.assertEqual(self.lines[p00 + 7], "  … 4 more seats (1 live)")  # lane-3/4/5 and agent-3
        self.assertEqual(self.lines[-1], "… 2 more projects")             # p12 and p14

    def test_incident_seats_never_hidden(self):
        self.assertTrue(any(l.startswith("p13 ") for l in self.lines))
        self.assertTrue(any(l.startswith("  lane-5 ") and "%1305" in l and "! turns" in l for l in self.lines))
        self.assertTrue(any(l.startswith("    agent-3 ") and "! context" in l for l in self.lines))
        self.assertFalse(any(l.startswith("p12 ") or l.startswith("p14 ") for l in self.lines))
        # p02 shows all four sub-agents, so only its three hidden parents are counted
        p02 = self.lines.index(next(l for l in self.lines if l.startswith("p02 ")))
        self.assertEqual(self.lines[p02 + 8], "  … 3 more seats (1 live)")

    def test_filter_shows_all_seats_of_the_project(self):
        lines = board.render(self.view, NOW, width=200, only=["p07"]).splitlines()
        rows = lines[lines.index(next(l for l in lines if l.startswith("PROJECT/SEAT"))) + 1:]
        self.assertEqual(len(rows), 1 + PARENTS + KIDS)
        self.assertTrue(rows[0].startswith("p07 "))
        self.assertNotIn("more", "\n".join(rows))

    def test_filter_lifts_the_project_limit(self):
        names = [f"p{p:02d}" for p in range(PROJECTS)]  # all 15, more than the 12-row limit
        lines = board.render(self.view, NOW, width=200, only=names).splitlines()
        self.assertEqual(sorted(l.split()[0] for l in lines if l[:1] == "p"), names)
        self.assertFalse(any("more" in l for l in lines))

    def test_filter_matches_unlisted_seats_by_their_own_project(self):
        snap = copy.deepcopy(self.snap)
        snap["projects"] = [p for p in snap["projects"] if p["project"] != "p05"]  # p05 has no row
        view = merge([contract.validate_snapshot(snap, strict=True)], [], NOW)
        lines = board.render(view, NOW, width=200, only=["p05"]).splitlines()
        rows = lines[lines.index(next(l for l in lines if l.startswith("PROJECT/SEAT"))) + 1:]
        self.assertTrue(rows[0].startswith("(unlisted) p05 "))
        self.assertEqual(len(rows), 1 + PARENTS + KIDS)
        self.assertEqual(sum(r.startswith("  p05-lane-") for r in rows), PARENTS)
        other = board.render(view, NOW, width=200, only=["p06"]).splitlines()
        self.assertFalse(any(l.startswith("(unlisted)") for l in other))

    def test_two_unlisted_projects_get_their_own_headings(self):
        # council round 2: both lack project rows; identically named lanes must stay apart
        snap = copy.deepcopy(self.snap)
        snap["projects"] = [p for p in snap["projects"] if p["project"] not in ("p05", "p06")]
        view = merge([contract.validate_snapshot(snap, strict=True)], [], NOW)
        lines = board.render(view, NOW, width=200, only=["p05", "p06"]).splitlines()
        heads = [l.split()[:2] for l in lines if l.startswith("(unlisted)")]
        self.assertEqual(heads, [["(unlisted)", "p05"], ["(unlisted)", "p06"]])  # p05 has more cached
        lanes = [l.split()[0] for l in lines if l.startswith("  p0")]
        self.assertEqual(lanes, [f"p05-lane-{k}" for k in range(PARENTS)] + [f"p06-lane-{k}" for k in range(PARENTS)])
        # and without a filter too, each keeps its own heading
        everything = board.render(view, NOW, width=200, projects=0).splitlines()
        self.assertEqual(sum(l.startswith("(unlisted) ") for l in everything), 2)

    def test_heavy_unlisted_project_competes_for_the_limit(self):
        # council round 3: twelve listed projects plus one unlisted heavier than all of them
        snap = copy.deepcopy(self.snap)
        snap["projects"] = snap["projects"][:12]
        snap["seats"] = [x for x in snap["seats"] if x["project"] in {p["project"] for p in snap["projects"]}]
        heavy = dict(copy.deepcopy(snap["seats"][0]), session="huge-s0", project="huge",
                     worktree="huge-main", cached_per_hour=10 ** 10, incidents=[])
        snap["seats"].append(heavy)
        view = merge([contract.validate_snapshot(snap, strict=True)], [], NOW)
        lines = board.render(view, NOW, width=200).splitlines()
        rows = [l for l in lines if l[:1] not in (" ", "…") and l.split()[0] not in ("PROJECT/SEAT",)]
        projects = [l for l in rows if l.startswith(("p", "(unlisted)"))]
        self.assertTrue(projects[0].startswith("(unlisted) huge "), projects[:2])
        self.assertEqual(len(projects), 12)          # still the 12-row limit
        self.assertIn("… 1 more projects", lines)      # the lightest listed one gives way

    def test_cli_flags(self):
        def run(*argv):
            out = io.StringIO()
            with contextlib.redirect_stderr(io.StringIO()):
                code = cli.main(["board", "--source", "-", "--now", "2026-11-28T08:00:00Z", *argv],
                                stdin=io.BytesIO(__import__("json").dumps(self.snap).encode()), out=out)
            return code, out.getvalue().splitlines()

        code, lines = run("--seats", "1", "--projects", "2")
        self.assertEqual(code, 0)
        self.assertIn("… 11 more projects", lines)        # p00, p01, and p02 and p13 for their incidents
        self.assertIn("  … 8 more seats (3 live)", lines)  # p00: one parent and one sub-agent kept
        code, lines = run("--project", "p03", "--project", "p04")
        self.assertEqual(sorted(l.split()[0] for l in lines if l[:1] == "p"), ["p03", "p04"])
        self.assertEqual(len(run("--seats", "0", "--projects", "0")[1]), 2 + 7 + 1 + 150 + PROJECTS)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            run("--seats", "-1")


class TestSubAgents(unittest.TestCase):
    def view(self, sessions):
        a = fixture(A)
        seat0 = a["seats"][0]
        seats = [dict(copy.deepcopy(seat0), session=s, cached_per_hour=c, incidents=[]) for s, c in sessions]
        snap = dict(copy.deepcopy(a), seats=seats, projects=[a["projects"][0]], incidents=[])
        return merge([contract.validate_snapshot(snap)], [], NOW)

    def test_siblings_are_distinguishable_under_their_parent(self):
        v = self.view([("par", 9_000_000), ("par/agent-x1", 5_000_000), ("par/agent-x2", 4_000_000)])
        rows = [l for l in board.render(v, NOW).splitlines() if l.startswith("  ")]
        self.assertEqual([r.split()[0] for r in rows[1:4]], ["lane-a", "agent-x1", "agent-x2"])
        self.assertTrue(rows[2].startswith("    agent-x1"))

    def test_orphan_sub_agent_stands_alone(self):
        v = self.view([("gone/agent-x1", 5_000_000)])
        self.assertIn("  lane-a/agent-x1", board.render(v, NOW))

    def test_hidden_parent_takes_its_sub_agents_into_the_count(self):
        v = self.view([(f"s{k}", 9_000_000 - k) for k in range(4)] + [("s3/agent-1", 1), ("s3/agent-2", 1)])
        text = board.render(v, NOW)
        self.assertIn("  … 3 more seats (3 live)", text)  # s3 and both of its sub-agents
        self.assertNotIn("agent-1", text)


if __name__ == "__main__":
    unittest.main()

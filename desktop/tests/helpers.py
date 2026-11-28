"""Shared test helpers: fixture loading and a fixed clock."""
import copy
import json
import os

from quotawatch import contract, merge

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")
A = os.path.join(FIXTURES, "snapshot-host-a.json")
B = os.path.join(FIXTURES, "snapshot-host-b.json")
NULLS = os.path.join(FIXTURES, "snapshot-nulls.json")


def fixture(path):
    with open(path, encoding="utf-8") as f:
        return contract.validate_snapshot(json.load(f))


def at(text):
    return contract.parse_time(text)


VIEW_ONLY = ("host", "burn_host", "stale")


def consistent(meter_, generated_at):
    """meter_ with its derived fields recomputed as of generated_at (TIME), so a
    test can change a percent or a time without hand-computing the rest."""
    m = merge.refresh_meter(meter_, contract.parse_time(generated_at))
    return {k: v for k, v in m.items() if k not in VIEW_ONLY}


def with_meters(snap, meters):
    """A validated copy of snap whose meters are replaced (sorted by id) and
    made consistent with its generated_at."""
    s = copy.deepcopy(snap)
    s["meters"] = sorted((consistent(m, s["generated_at"]) for m in meters), key=lambda m: m["id"])
    return contract.validate_snapshot(s)


def meter(base, **changes):
    m = copy.deepcopy(base)
    m.update(changes)
    return m

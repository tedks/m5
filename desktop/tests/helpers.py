"""Shared test helpers: fixture loading and a fixed clock."""
import copy
import json
import os

from quotawatch import contract

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures")
A = os.path.join(FIXTURES, "snapshot-host-a.json")
B = os.path.join(FIXTURES, "snapshot-host-b.json")
NULLS = os.path.join(FIXTURES, "snapshot-nulls.json")


def fixture(path):
    with open(path, encoding="utf-8") as f:
        return contract.validate_snapshot(json.load(f))


def at(text):
    return contract.parse_time(text)


def with_meters(snap, meters):
    """A validated copy of snap whose meters are replaced (sorted by id)."""
    s = copy.deepcopy(snap)
    s["meters"] = sorted(meters, key=lambda m: m["id"])
    return contract.validate_snapshot(s)


def meter(base, **changes):
    m = copy.deepcopy(base)
    m.update(changes)
    return m

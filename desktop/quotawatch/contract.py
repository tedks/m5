"""The two contracts, as validators. Standard library only.

This file is the executable form of docs/specs/quota-service.md. The quota
service vendors a byte-identical copy for its own boundary test, so a change
here is a contract change: bump the schema, do not edit in place.

Both validators raise ValueError naming the first offending path. Unknown
keys are allowed (consumers must ignore them); missing or mistyped known keys
are not.
"""
import math
import re
from datetime import datetime, timezone

SNAPSHOT = "quota-snapshot/1"
OBSERVATION = "quota-observation/1"
PROVIDERS = ("anthropic", "openai", "google", "github")
METER_ID = re.compile(r"[a-z0-9_]+(\.[a-z0-9_]+)*\Z")
SOURCE = re.compile(r"[a-z0-9._-]{1,64}\Z")
LABEL = re.compile(r"[\x20-\x7e]{1,15}\Z")
TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z\Z")
CONDITIONS = ("turns", "cached", "context", "broad")
# Meter ids whose window length is part of their meaning. An observation may
# leave window_minutes null for these (the service stores the defined value)
# but may not state a different one: consumers key decisions on these windows.
FIXED_WINDOWS = {"anthropic.five_hour": 300, "anthropic.seven_day": 10080, "openai": 10080}
SCOPED_PREFIX = "anthropic.seven_day.model."
MAX_FUTURE_SECONDS = 300
MAX_AGE_SECONDS = 86400


def parse_time(value):
    """A contract TIME as an aware datetime, or None."""
    if not isinstance(value, str) or not TIME.match(value):
        return None
    try:
        return datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError:
        return None


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def _int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def _check(obj, path, spec):
    """spec: {key: predicate}. Every key is required; predicates admit null themselves."""
    if not isinstance(obj, dict):
        raise ValueError(f"{path}: not an object")
    for key, ok in spec.items():
        if key not in obj:
            raise ValueError(f"{path}.{key}: missing")
        if not ok(obj[key]):
            raise ValueError(f"{path}.{key}: invalid value {obj[key]!r}")


def _or_null(pred):
    return lambda v: v is None or pred(v)


_time = lambda v: parse_time(v) is not None
_str = lambda v: isinstance(v, str)
_bool = lambda v: isinstance(v, bool)
_pct = lambda v: _num(v) and 0 <= v <= 100
_nonneg = lambda v: _num(v) and v >= 0
_nonneg_int = lambda v: _int(v) and v >= 0
_share = lambda v: _num(v) and 0 <= v <= 1


def meter_id_ok(value):
    return isinstance(value, str) and bool(METER_ID.match(value)) and value.split(".")[0] in PROVIDERS


def fixed_window(meter_id):
    """The window in minutes that this id defines, or None when the id does not fix one."""
    if meter_id.startswith(SCOPED_PREFIX):
        return FIXED_WINDOWS["anthropic.seven_day"]
    return FIXED_WINDOWS.get(meter_id)


def is_scoped(meter_id):
    """True for a meter narrower than the account-wide window: more than two id components."""
    return meter_id.count(".") >= 2


METER = {
    "id": meter_id_ok,
    "provider": lambda v: v in PROVIDERS,
    "label": lambda v: isinstance(v, str) and bool(LABEL.match(v)),
    "window_minutes": _or_null(lambda v: _int(v) and v > 0),
    "used_percent": _or_null(_pct),
    "resets_at": _or_null(_time),
    "observed_at": _time,
    "age_seconds": _int,
    "expired": _bool,
    "seconds_to_reset": _or_null(_nonneg_int),
    "allowance_pct_per_hour": _or_null(_nonneg),
    "burn_pct_per_hour": _or_null(_num),
    "exhausts_before_reset": _or_null(_bool),
    "source": _str,
}
SEAT = {
    "session": _str, "provider": _str, "model": _str, "project": _str, "worktree": _str,
    "pane": _or_null(lambda v: isinstance(v, str) and re.match(r"%\d+\Z", v) is not None),
    "live": _bool, "first": _time, "last": _time,
    "turns_per_hour": _nonneg,
    "cached_per_hour": _nonneg_int, "uncached_per_hour": _nonneg_int, "output_per_hour": _nonneg_int,
    "avg_context": _nonneg_int, "cached_share": _share,
    "incidents": lambda v: isinstance(v, list) and all(c in CONDITIONS for c in v),
}
PROJECT = {
    "project": _str, "provider": _str, "seats": _nonneg_int, "live_seats": _nonneg_int,
    "turns_per_hour": _nonneg,
    "cached_per_hour": _nonneg_int, "uncached_per_hour": _nonneg_int, "output_per_hour": _nonneg_int,
    "cached_share": _share,
}
INCIDENT = {
    "key": _str, "condition": lambda v: v in CONDITIONS,
    "phase": lambda v: v in ("breach", "recovered"),
    "since": _time, "recovered": _or_null(_time),
    "session": _or_null(_str), "project": _or_null(_str), "model": _or_null(_str),
    "pane": _or_null(_str), "detail": _or_null(_str),
}
TOP = {
    "schema": lambda v: v == SNAPSHOT,
    "generated_at": _time,
    "host": lambda v: isinstance(v, str) and v != "",
    "window_minutes": lambda v: _int(v) and v > 0,
    "store": lambda v: isinstance(v, dict),
    "meters": lambda v: isinstance(v, list),
    "posture": _or_null(lambda v: isinstance(v, dict)),
    "seats": lambda v: isinstance(v, list),
    "projects": lambda v: isinstance(v, list),
    "incidents": lambda v: isinstance(v, list),
    "errors": lambda v: isinstance(v, dict) and all(
        isinstance(k, str) and isinstance(r, str) for k, r in v.items()),
}


def validate_snapshot(obj):
    """Return obj if it is a well-formed quota-snapshot/1, else raise ValueError."""
    if not isinstance(obj, dict) or obj.get("schema") != SNAPSHOT:
        raise ValueError(f"$.schema: expected {SNAPSHOT!r}, got "
                         f"{obj.get('schema') if isinstance(obj, dict) else obj!r}")
    _check(obj, "$", TOP)
    _check(obj["store"], "$.store", {"scanned": _bool, "age_seconds": _or_null(_nonneg_int)})
    for name, spec in (("meters", METER), ("seats", SEAT), ("projects", PROJECT), ("incidents", INCIDENT)):
        for i, item in enumerate(obj[name]):
            _check(item, f"$.{name}[{i}]", spec)
    for i, m in enumerate(obj["meters"]):
        path = f"$.meters[{i}]"
        if m["provider"] != m["id"].split(".")[0]:
            raise ValueError(f"{path}.provider: does not match id {m['id']!r}")
        if m["expired"] and (m["used_percent"] is not None or m["seconds_to_reset"] is not None):
            raise ValueError(f"{path}: an expired meter carries no used_percent or seconds_to_reset")
    for i, inc in enumerate(obj["incidents"]):
        if inc["phase"] == "recovered" and inc["recovered"] is None:
            raise ValueError(f"$.incidents[{i}].recovered: a recovered incident needs its recovery time")
    ids = [m["id"] for m in obj["meters"]]
    if ids != sorted(ids) or len(set(ids)) != len(ids):
        raise ValueError("$.meters: must be sorted by id with no duplicates")
    return obj


def validate_observation(obj, now=None):
    """Return obj if it is an acceptable quota-observation/1, else raise ValueError.

    now (aware datetime, default the current time) bounds observed_at: at most
    5 minutes ahead and at most 24 hours behind.
    """
    if not isinstance(obj, dict) or obj.get("schema") != OBSERVATION:
        raise ValueError(f"$.schema: expected {OBSERVATION!r}")
    _check(obj, "$", {
        "source": lambda v: isinstance(v, str) and bool(SOURCE.match(v)),
        "observed_at": _time,
        "meters": lambda v: isinstance(v, list) and len(v) > 0,
    })
    observed = parse_time(obj["observed_at"])
    now = now or datetime.now(timezone.utc)
    ahead = (observed - now).total_seconds()
    if ahead > MAX_FUTURE_SECONDS:
        raise ValueError("$.observed_at: in the future")
    if -ahead > MAX_AGE_SECONDS:
        raise ValueError("$.observed_at: older than 24 hours")
    seen = set()
    for i, m in enumerate(obj["meters"]):
        path = f"$.meters[{i}]"
        _check(m, path, {
            "id": meter_id_ok, "used_percent": _pct,
            "window_minutes": _or_null(lambda v: _int(v) and v > 0),
            "resets_at": _or_null(_time),
        })
        if m["id"] in seen:
            raise ValueError(f"{path}.id: duplicate {m['id']!r}")
        seen.add(m["id"])
        fixed = fixed_window(m["id"])
        if fixed is not None and m["window_minutes"] not in (None, fixed):
            raise ValueError(f"{path}.window_minutes: {m['id']} is a {fixed}-minute window")
        if m["resets_at"] is not None and parse_time(m["resets_at"]) <= observed:
            raise ValueError(f"{path}.resets_at: not after observed_at")
    return obj

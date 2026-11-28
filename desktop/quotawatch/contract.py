"""The two contracts, as validators. Standard library only.

This file is the executable form of docs/specs/quota-service.md. The quota
service vendors a byte-identical copy for its own boundary test, so a change
here is a contract change.

Both validators raise ValueError naming the first offending path, and nothing
else, whatever they are given.

validate_snapshot has two modes. A consumer uses the default: unknown keys are
ignored, as the spec requires of consumers. A producer's boundary test uses
strict=True, which also rejects unknown keys, because a producer must not emit
anything the contract does not name. validate_observation is always strict:
the service stores nothing it was not told to expect.

What the validators cannot prove: that a free-text field holds no private
content. They bound every such field's length and characters and forbid path
separators where no legitimate value has one; the rule that producers put only
counts, labels and fixed-vocabulary reasons in them is the spec's.
"""
import math
import re
from datetime import datetime, timedelta, timezone

SNAPSHOT = "quota-snapshot/1"
OBSERVATION = "quota-observation/1"
PROVIDERS = ("anthropic", "openai", "google", "github")
POSTURE_PROVIDERS = ("openai", "anthropic")
CONDITIONS = ("turns", "cached", "context", "broad")
ERROR_PARTS = ("store", "meters", "posture", "seats", "projects", "incidents")

METER_ID = re.compile(r"[a-z0-9_]+(\.[a-z0-9_]+)+\Z")
# The two Codex windows keep the names the store has always used.
LEGACY_IDS = ("openai", "openai.secondary")
# Ids whose window length is part of their meaning, with every id scoped
# beneath them. `openai` is fixed exactly; `openai.secondary` is whatever
# other window Codex reports, so consumers read its window_minutes.
FIXED_PREFIXES = (("anthropic.five_hour", 300), ("anthropic.seven_day", 10080))
FIXED_EXACT = {"openai": 10080}

SOURCE_ID = re.compile(r"[a-z0-9._-]{1,64}\Z")                 # an observation's source
SOURCE_TEXT = re.compile(r"[\x20-\x2e\x30-\x7e]{1,96}\Z")       # a meter's source: printable, no '/'
LABEL = re.compile(r"[\x20-\x39\x3b-\x7e]{1,15}\Z")             # printable ASCII, no ':'
NAME = re.compile(r"[^/\x00-\x1f\x7f]{0,128}\Z")                # project, worktree, model
SESSION = re.compile(r"[A-Za-z0-9._:@-]{1,128}(/[A-Za-z0-9._:@-]{1,128})?\Z")
PANE = re.compile(r"%\d{1,9}\Z")
TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?Z\Z")
ERROR_KEY = re.compile(r"(%s)(\.[a-z0-9_.-]{1,64})?\Z" % "|".join(ERROR_PARTS))
# A reason is one line with no path separator: an exception message that
# carries a file path is replaced by the producer, not forwarded.
REASON = re.compile(r"[^/\\\x00-\x1f\x7f]{1,200}\Z")
# An incident detail is a numeric summary such as "turns/h 315>300". The only
# '/' allowed is a rate unit (/h, /s, /min, /60m), so a path cannot ride in it.
DETAIL = re.compile(r"(?:[^/\\\x00-\x1f\x7f]|/(?:h|s|min|\d{1,5}m)(?![A-Za-z0-9_]))*\Z")
DETAIL_MAX = 160

MAX_FUTURE_SECONDS = 300      # clock skew tolerated between an observer and the service
MAX_AGE_SECONDS = 86400       # an observation older than this is not news
STALE_SECONDS = 6 * 3600      # a reading older than this is shown as unknown
SLACK_SECONDS = 2             # rounding between a producer's clock reads


# ---------------------------------------------------------------- primitives

def parse_time(value):
    """A contract TIME as an aware datetime, or None."""
    if not isinstance(value, str) or not TIME.match(value):
        return None
    try:
        return datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError:
        return None


def _int(v):
    return isinstance(v, int) and not isinstance(v, bool) and abs(v) < 10 ** 12


def _num(v):
    if isinstance(v, bool):
        return False
    if isinstance(v, int):
        return abs(v) < 10 ** 12
    return isinstance(v, float) and math.isfinite(v) and abs(v) < 1e12


def _or_null(pred):
    return lambda v: v is None or pred(v)


def _matches(pattern):
    return lambda v: isinstance(v, str) and pattern.match(v) is not None


_time = lambda v: parse_time(v) is not None
_bool = lambda v: isinstance(v, bool)
_pct = lambda v: _num(v) and 0 <= v <= 100
_nonneg = lambda v: _num(v) and v >= 0
_nonneg_int = lambda v: _int(v) and v >= 0
_pos_int = lambda v: _int(v) and v > 0
_share = lambda v: _num(v) and 0 <= v <= 1
_name = _matches(NAME)


def _detail(v):
    return isinstance(v, str) and len(v) <= DETAIL_MAX and DETAIL.match(v) is not None


def _check(obj, path, spec, strict=False, optional=()):
    """spec: {key: predicate}. Every key is required unless named in optional;
    predicates admit null themselves. strict also rejects keys not in spec."""
    if not isinstance(obj, dict):
        raise ValueError(f"{path}: not an object")
    for key, ok in spec.items():
        if key not in obj:
            if key in optional:
                continue
            raise ValueError(f"{path}.{key}: missing")
        if not ok(obj[key]):
            raise ValueError(f"{path}.{key}: invalid value {str(obj[key])[:80]!r}")
    if strict:
        for key in obj:
            if key not in spec:
                raise ValueError(f"{path}.{str(key)[:80]}: unknown key")


def _pair(pred):
    """An object with exactly the two posture providers as keys."""
    return lambda v: (isinstance(v, dict) and set(v) == set(POSTURE_PROVIDERS)
                      and all(pred(v[p]) for p in POSTURE_PROVIDERS))


# ---------------------------------------------------------------- meter ids

def meter_id_ok(value):
    if not isinstance(value, str) or len(value) > 96:
        return False
    if value in LEGACY_IDS:
        return True
    return METER_ID.match(value) is not None and value.split(".")[0] in PROVIDERS


def fixed_window(meter_id):
    """The window in minutes that this id defines, or None when the id does not fix one."""
    if meter_id in FIXED_EXACT:
        return FIXED_EXACT[meter_id]
    for prefix, minutes in FIXED_PREFIXES:
        if meter_id == prefix or meter_id.startswith(prefix + "."):
            return minutes
    return None


def is_scoped(meter_id):
    """True for a meter narrower than the account-wide window: more than two id components."""
    return meter_id.count(".") >= 2


def is_stale(observed_at, now):
    """True when a reading taken at observed_at (aware datetime) is too old to show as current."""
    return (now - observed_at).total_seconds() > STALE_SECONDS


def _window_bounds(path, meter_id, window_minutes, observed, resets, allow_null_window):
    """Shared by both contracts: the id's window, and a reset no further away than one window."""
    fixed = fixed_window(meter_id)
    if fixed is not None:
        if window_minutes is None:
            if not allow_null_window:
                raise ValueError(f"{path}.window_minutes: {meter_id} is a {fixed}-minute window")
        elif window_minutes != fixed:
            raise ValueError(f"{path}.window_minutes: {meter_id} is a {fixed}-minute window")
    if resets is None:
        return
    if resets <= observed:
        raise ValueError(f"{path}.resets_at: not after the observation")
    window = fixed if fixed is not None else window_minutes
    if window is not None and resets > observed + timedelta(minutes=window, seconds=MAX_FUTURE_SECONDS):
        raise ValueError(f"{path}.resets_at: more than one {window}-minute window after the observation")


# ---------------------------------------------------------------- snapshot

METER = {
    "id": meter_id_ok,
    "provider": lambda v: v in PROVIDERS,
    "label": _matches(LABEL),
    "window_minutes": _or_null(_pos_int),
    "used_percent": _or_null(_pct),
    "resets_at": _or_null(_time),
    "observed_at": _time,
    "age_seconds": _int,
    "expired": _bool,
    "seconds_to_reset": _or_null(_nonneg_int),
    "allowance_pct_per_hour": _or_null(_nonneg),
    "burn_pct_per_hour": _or_null(_num),
    "exhausts_before_reset": _or_null(_bool),
    "source": _matches(SOURCE_TEXT),
}
SEAT = {
    "session": _matches(SESSION), "provider": lambda v: v in PROVIDERS,
    "model": _name, "project": _name, "worktree": _name,
    "pane": _or_null(_matches(PANE)),
    "live": _bool, "first": _time, "last": _time,
    "turns_per_hour": _nonneg,
    "cached_per_hour": _nonneg_int, "uncached_per_hour": _nonneg_int, "output_per_hour": _nonneg_int,
    "avg_context": _nonneg_int, "cached_share": _share,
    "incidents": lambda v: (isinstance(v, list) and all(c in CONDITIONS for c in v)
                            and len(set(v)) == len(v)),
}
PROJECT = {
    "project": _name, "provider": lambda v: v in PROVIDERS,
    "seats": _nonneg_int, "live_seats": _nonneg_int,
    "turns_per_hour": _nonneg,
    "cached_per_hour": _nonneg_int, "uncached_per_hour": _nonneg_int, "output_per_hour": _nonneg_int,
    "cached_share": _share,
}
INCIDENT = {
    "key": lambda v: isinstance(v, str) and 0 < len(v) <= 300 and "\n" not in v,
    "condition": lambda v: v in CONDITIONS,
    "phase": lambda v: v in ("breach", "recovered"),
    "since": _time, "recovered": _or_null(_time),
    "session": _or_null(_matches(SESSION)), "project": _or_null(_name), "model": _or_null(_name),
    "pane": _or_null(_matches(PANE)), "detail": _or_null(_detail),
}
POSTURE = {
    "provider": lambda v: v in POSTURE_PROVIDERS + ("none",),
    "reason": _matches(REASON),
    "gated": _pair(_bool),
    "scores": _pair(_or_null(_nonneg)),
    "used_percent": _pair(_or_null(_pct)),
    "resets_at": _pair(_time),
    "stale": _pair(_bool),
    "staleness": lambda v: isinstance(v, dict),
}
STALENESS = {
    "stale": _bool, "newest_observed": _time, "age_seconds": _nonneg_int,
    "expired": lambda v: isinstance(v, dict) and all(
        meter_id_ok(k) and _nonneg_int(a) for k, a in v.items()),
}
TOP = {
    "schema": lambda v: v == SNAPSHOT,
    "generated_at": _time,
    "host": lambda v: isinstance(v, str) and re.match(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z", v) is not None,
    "window_minutes": _pos_int,
    "store": lambda v: isinstance(v, dict),
    "meters": lambda v: isinstance(v, list),
    "posture": _or_null(lambda v: isinstance(v, dict)),
    "seats": lambda v: isinstance(v, list),
    "projects": lambda v: isinstance(v, list),
    "incidents": lambda v: isinstance(v, list),
    "errors": lambda v: isinstance(v, dict) and all(
        isinstance(k, str) and ERROR_KEY.match(k) is not None
        and isinstance(r, str) and REASON.match(r) is not None for k, r in v.items()),
}


def _meter_consistency(m, path, generated):
    """The derived fields must follow from the absolute times; a consumer acts on them."""
    if m["provider"] != m["id"].split(".")[0]:
        raise ValueError(f"{path}.provider: does not match id {m['id']!r}")
    observed = parse_time(m["observed_at"])
    resets = parse_time(m["resets_at"]) if m["resets_at"] is not None else None
    age = (generated - observed).total_seconds()
    if age < -MAX_FUTURE_SECONDS:
        raise ValueError(f"{path}.observed_at: after generated_at")
    if abs(m["age_seconds"] - age) > SLACK_SECONDS:
        raise ValueError(f"{path}.age_seconds: is not generated_at minus observed_at")
    _window_bounds(path, m["id"], m["window_minutes"], observed, resets, allow_null_window=False)
    if m["expired"] != (resets is not None and resets <= generated):
        raise ValueError(f"{path}.expired: is not (resets_at <= generated_at)")
    if m["expired"]:
        for key in ("used_percent", "seconds_to_reset", "allowance_pct_per_hour",
                    "burn_pct_per_hour", "exhausts_before_reset"):
            if m[key] is not None:
                raise ValueError(f"{path}.{key}: an expired meter carries only its times")
        return
    if m["used_percent"] is None:
        raise ValueError(f"{path}.used_percent: null on a meter that has not expired")
    if resets is None:
        for key in ("seconds_to_reset", "allowance_pct_per_hour"):
            if m[key] is not None:
                raise ValueError(f"{path}.{key}: needs a resets_at")
    else:
        left = (resets - generated).total_seconds()
        if m["seconds_to_reset"] is None or abs(m["seconds_to_reset"] - left) > SLACK_SECONDS:
            raise ValueError(f"{path}.seconds_to_reset: is not resets_at minus generated_at")
    if m["exhausts_before_reset"] is not None and m["burn_pct_per_hour"] is None:
        raise ValueError(f"{path}.exhausts_before_reset: needs a burn_pct_per_hour")


def validate_snapshot(obj, strict=False):
    """Return obj if it is a well-formed quota-snapshot/1, else raise ValueError.

    strict=True is for producers: unknown keys are rejected at every level.
    """
    try:
        return _validate_snapshot(obj, strict)
    except (TypeError, OverflowError, RecursionError) as error:  # hostile shapes
        raise ValueError(f"$: malformed ({type(error).__name__})") from None


def _validate_snapshot(obj, strict):
    if not isinstance(obj, dict) or obj.get("schema") != SNAPSHOT:
        got = obj.get("schema") if isinstance(obj, dict) else type(obj).__name__
        raise ValueError(f"$.schema: expected {SNAPSHOT!r}, got {str(got)[:40]!r}")
    _check(obj, "$", TOP, strict)
    generated = parse_time(obj["generated_at"])
    _check(obj["store"], "$.store", {"scanned": _bool, "age_seconds": _or_null(_nonneg_int)}, strict)
    for name, spec in (("meters", METER), ("seats", SEAT), ("projects", PROJECT), ("incidents", INCIDENT)):
        for i, item in enumerate(obj[name]):
            _check(item, f"$.{name}[{i}]", spec, strict)
    for i, m in enumerate(obj["meters"]):
        _meter_consistency(m, f"$.meters[{i}]", generated)
    ids = [m["id"] for m in obj["meters"]]
    if ids != sorted(ids) or len(set(ids)) != len(ids):
        raise ValueError("$.meters: must be sorted by id with no duplicates")
    for i, inc in enumerate(obj["incidents"]):
        if (inc["phase"] == "recovered") != (inc["recovered"] is not None):
            raise ValueError(f"$.incidents[{i}].recovered: set exactly when phase is recovered")
    if obj["posture"] is not None:
        _check(obj["posture"], "$.posture", POSTURE, strict)
        _check(obj["posture"]["staleness"], "$.posture.staleness", STALENESS, strict)
    return obj


# ---------------------------------------------------------------- observation

OBSERVATION_TOP = {
    "schema": lambda v: v == OBSERVATION,
    "source": _matches(SOURCE_ID),
    "observed_at": _time,
    "meters": lambda v: isinstance(v, list) and 0 < len(v) <= 32,
}
OBSERVED_METER = {
    "id": meter_id_ok, "used_percent": _pct,
    "window_minutes": _or_null(_pos_int),
    "resets_at": _or_null(_time),
}


def validate_observation(obj, now=None):
    """Return obj if it is an acceptable quota-observation/1, else raise ValueError.

    now (aware datetime, default the current time) bounds observed_at: at most
    5 minutes ahead and at most 24 hours behind. Unknown keys are rejected.
    """
    if now is None:
        now = datetime.now(timezone.utc)
    if not isinstance(now, datetime) or now.tzinfo is None:
        raise ValueError("now: must be a timezone-aware datetime")
    try:
        return _validate_observation(obj, now)
    except (TypeError, OverflowError, RecursionError) as error:
        raise ValueError(f"$: malformed ({type(error).__name__})") from None


def _validate_observation(obj, now):
    if not isinstance(obj, dict) or obj.get("schema") != OBSERVATION:
        raise ValueError(f"$.schema: expected {OBSERVATION!r}")
    _check(obj, "$", OBSERVATION_TOP, strict=True)
    observed = parse_time(obj["observed_at"])
    ahead = (observed - now).total_seconds()
    if ahead > MAX_FUTURE_SECONDS:
        raise ValueError("$.observed_at: in the future")
    if -ahead > MAX_AGE_SECONDS:
        raise ValueError("$.observed_at: older than 24 hours")
    seen = set()
    for i, m in enumerate(obj["meters"]):
        path = f"$.meters[{i}]"
        _check(m, path, OBSERVED_METER, strict=True)
        if m["id"] in seen:
            raise ValueError(f"{path}.id: duplicate {m['id']!r}")
        seen.add(m["id"])
        resets = parse_time(m["resets_at"]) if m["resets_at"] is not None else None
        _window_bounds(path, m["id"], m["window_minutes"], observed, resets, allow_null_window=True)
    return obj

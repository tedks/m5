"""Merge snapshots from several hosts into one view, aged against a given `now`.

The view is quotawatch's own in-memory shape (printed by `quotawatch
snapshot`); it is not a contract and may change with the frontend.

  {
    "view": "quotawatch-view",
    "now": TIME,                      # what every age below is measured against
    "cached_share_scope": "host",     # seat/project cached_share is a share of
                                      # that provider's tokens on its own host,
                                      # never of the merged total
    "hosts": [{"host", "generated_at", "window_minutes", "scanned",
               "store_age_seconds" (int|null), "store_stale" (bool),
               "posture", "errors", "_store_age_at_generation"}],
    "failed": [{"source": SPEC, "reason": str}],
    "meters": [Meter + {"host", "stale"}],   # one per id, sorted by id
    "seats": [Seat + {"host"}],               # by cached_per_hour, largest first
    "projects": [Project + {"host"}],         # same order
    "incidents": [Incident + {"host"}],
  }

Rules:
- Meters are account-wide: per id the reading with the newest observed_at
  wins (ties keep the earlier source), and `host` says who supplied it.
- Two snapshots from the same `host` name are the same counts twice; only the
  one generated last is kept.
- Ages are recomputed from absolute times (observed_at, resets_at,
  generated_at), so re-ageing a view with reage() is idempotent and a cached
  snapshot rendered later does not under-report its ages. A meter whose
  resets_at has passed by `now` becomes expired (used_percent and
  seconds_to_reset null), as the contract requires.
- A store age that is null (unknown) counts as stale.
"""
from datetime import datetime, timezone

from .contract import parse_time

STALE_METER_SECONDS = 6 * 3600
STALE_STORE_SECONDS = 20 * 60


def format_time(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _seconds(later, earlier):
    return int((later - earlier).total_seconds())


def refresh_meter(meter, now):
    """A copy of `meter` with age, expiry, time to reset and allowance as of `now`."""
    m = dict(meter)
    observed = parse_time(m.get("observed_at"))
    resets = parse_time(m.get("resets_at"))
    if observed is not None:
        m["age_seconds"] = max(0, _seconds(now, observed))
    if not m.get("expired") and resets is not None:
        left = (resets - now).total_seconds()
        if left <= 0:
            m.update(expired=True, used_percent=None, seconds_to_reset=None,
                     allowance_pct_per_hour=None, exhausts_before_reset=None)
        else:
            m["seconds_to_reset"] = int(left)
            if m.get("used_percent") is not None:
                m["allowance_pct_per_hour"] = round((100 - m["used_percent"]) / (left / 3600), 3)
    m["stale"] = m.get("age_seconds", 0) > STALE_METER_SECONDS
    return m


def refresh_host(host, now):
    h = dict(host)
    base = h.get("_store_age_at_generation")
    generated = parse_time(h.get("generated_at"))
    if base is None or generated is None:
        h["store_age_seconds"] = None
    else:
        h["store_age_seconds"] = base + max(0, _seconds(now, generated))
    age = h["store_age_seconds"]
    h["store_stale"] = age is None or age > STALE_STORE_SECONDS
    return h


def reage(view, now):
    """The same view with every age measured against `now`."""
    v = dict(view)
    v["now"] = format_time(now)
    v["meters"] = [refresh_meter(m, now) for m in view["meters"]]
    v["hosts"] = [refresh_host(h, now) for h in view["hosts"]]
    return v


def merge(snapshots, errors, now):
    """snapshots: validated quota-snapshot/1 dicts; errors: (spec, reason) pairs
    for sources that failed; now: aware datetime. Returns the view."""
    by_host = {}
    for snap in snapshots:
        prev = by_host.get(snap["host"])
        if prev is None or parse_time(snap["generated_at"]) > parse_time(prev["generated_at"]):
            by_host[snap["host"]] = snap

    hosts, meters, seats, projects, incidents = [], {}, [], [], []
    for name, snap in by_host.items():
        hosts.append({
            "host": name,
            "generated_at": snap["generated_at"],
            "window_minutes": snap["window_minutes"],
            "scanned": snap["store"].get("scanned"),
            "_store_age_at_generation": snap["store"].get("age_seconds"),
            "posture": snap["posture"],
            "errors": dict(snap["errors"]),
        })
        for m in snap["meters"]:
            best = meters.get(m["id"])
            if best is None or parse_time(m["observed_at"]) > parse_time(best["observed_at"]):
                meters[m["id"]] = dict(m, host=name)
        seats += [dict(s, host=name) for s in snap["seats"]]
        projects += [dict(p, host=name) for p in snap["projects"]]
        incidents += [dict(i, host=name) for i in snap["incidents"]]

    view = {
        "view": "quotawatch-view",
        "cached_share_scope": "host",
        "hosts": hosts,
        "failed": [{"source": spec, "reason": reason} for spec, reason in errors],
        "meters": [meters[k] for k in sorted(meters)],
        "seats": sorted(seats, key=lambda s: -s["cached_per_hour"]),
        "projects": sorted(projects, key=lambda p: -p["cached_per_hour"]),
        "incidents": incidents,
    }
    return reage(view, now)


def utcnow():
    return datetime.now(timezone.utc)

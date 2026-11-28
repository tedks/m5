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
    "meters": [Meter + {"host", "burn_host", "stale"}],  # one per id, sorted by id
    "seats": [Seat + {"host"}],               # by cached_per_hour, largest first
    "projects": [Project + {"host"}],         # same order
    "incidents": [Incident + {"host"}],
  }

Rules (docs/specs/quota-service.md, "Several hosts"):
- Meters are account-wide. Per id the reading with the newest observed_at
  wins; on a tie the higher used_percent (an expired reading counts as -1);
  on a further tie the earlier source.
- A reading observed more than MAX_FUTURE_SECONDS after `now` is not
  eligible: it is left out and named in its host's errors as
  `meters.<id>`, so one skewed clock cannot mask the other hosts.
- burn_pct_per_hour and exhausts_before_reset are one host's measurement.
  When the winner has no burn, both come from the freshest other eligible
  reading of the same window (same id and resets_at) that has one;
  `burn_host` names the host they came from (null when there is no burn).
- Two snapshots from the same `host` name are the same counts twice; only the
  one generated last is kept.
- Ages are recomputed from absolute times (observed_at, resets_at,
  generated_at), so reage() is idempotent and a re-aged meter satisfies the
  contract's derived-field rules relative to `now`: expired exactly when
  resets_at <= now, and then carrying only its times. Ages are not clamped,
  so they can be slightly negative under clock skew, as the contract allows.
- A meter is stale per contract.is_stale (older than 6 h at `now`). A store
  whose last completed scan is older than 20 minutes, or that was never
  scanned (null age), is stale.
"""
from datetime import datetime, timezone

from .contract import MAX_FUTURE_SECONDS, is_stale, parse_time

STALE_STORE_SECONDS = 20 * 60
_DERIVED = ("used_percent", "seconds_to_reset", "allowance_pct_per_hour",
            "burn_pct_per_hour", "exhausts_before_reset")


def format_time(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _seconds(later, earlier):
    return int(round((later - earlier).total_seconds()))


def refresh_meter(meter, now):
    """A copy of `meter` with age, expiry, time to reset and allowance as of `now`."""
    m = dict(meter)
    observed = parse_time(m.get("observed_at"))
    resets = parse_time(m.get("resets_at"))
    if observed is not None:
        m["age_seconds"] = _seconds(now, observed)
    if resets is not None and resets <= now:
        m["expired"] = True
    if m.get("expired"):
        m.update(dict.fromkeys(_DERIVED))
        m["burn_host"] = None
    elif resets is not None:
        left = (resets - now).total_seconds()
        m["seconds_to_reset"] = int(left)
        if m.get("used_percent") is not None:
            m["allowance_pct_per_hour"] = round((100 - m["used_percent"]) / (left / 3600), 3)
    m["stale"] = observed is None or is_stale(observed, now)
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


def _rank(m):
    used = m["used_percent"]
    return parse_time(m["observed_at"]), -1 if used is None else used


def _pick_meters(readings):
    """readings: eligible meter dicts with `host`, in source order -> {id: winner}."""
    by_id = {}
    for m in readings:
        by_id.setdefault(m["id"], []).append(m)
    winners = {}
    for mid, group in by_id.items():
        best = group[0]
        for m in group[1:]:
            if _rank(m) > _rank(best):
                best = m
        best = dict(best, burn_host=best["host"] if best["burn_pct_per_hour"] is not None else None)
        if best["burn_pct_per_hour"] is None:
            donors = [m for m in group if m is not best and m["burn_pct_per_hour"] is not None
                      and m["resets_at"] == best["resets_at"] and m["resets_at"] is not None]
            if donors:
                d = max(donors, key=lambda m: parse_time(m["observed_at"]))
                best.update(burn_pct_per_hour=d["burn_pct_per_hour"],
                            exhausts_before_reset=d["exhausts_before_reset"], burn_host=d["host"])
        winners[mid] = best
    return winners


def merge(snapshots, errors, now):
    """snapshots: validated quota-snapshot/1 dicts; errors: (spec, reason) pairs
    for sources that failed; now: aware datetime. Returns the view."""
    by_host = {}
    for snap in snapshots:
        prev = by_host.get(snap["host"])
        if prev is None or parse_time(snap["generated_at"]) > parse_time(prev["generated_at"]):
            by_host[snap["host"]] = snap

    hosts, readings, seats, projects, incidents = [], [], [], [], []
    for name, snap in by_host.items():
        host_errors = dict(snap["errors"])
        for m in snap["meters"]:
            ahead = _seconds(parse_time(m["observed_at"]), now)
            if ahead > MAX_FUTURE_SECONDS:
                host_errors[f"meters.{m['id']}"] = (
                    f"observed {ahead}s ahead of this frontend's clock; not used")
            else:
                readings.append(dict(m, host=name))
        hosts.append({
            "host": name,
            "generated_at": snap["generated_at"],
            "window_minutes": snap["window_minutes"],
            "scanned": snap["store"].get("scanned"),
            "_store_age_at_generation": snap["store"].get("age_seconds"),
            "posture": snap["posture"],
            "errors": host_errors,
        })
        seats += [dict(s, host=name) for s in snap["seats"]]
        projects += [dict(p, host=name) for p in snap["projects"]]
        incidents += [dict(i, host=name) for i in snap["incidents"]]

    meters = _pick_meters(readings)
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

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
    "dropped": [{"host", "id", "provider"}],  # readings too far ahead of the clock
    "seats": [Seat + {"host"}],               # by cached_per_hour, largest first
    "projects": [Project + {"host"}],         # same order
    "incidents": [Incident + {"host"}],
    "_inputs": {"snapshots", "errors"},  # what reage() merges again; hosts sorted by name
  }

Rules (docs/specs/quota-service.md, "Several hosts"):
- Meters are account-wide. Per id the winner is, in order: the newest
  observed_at; a live reading over one expired at `now`; the higher
  used_percent; the later resets_at; the host whose name sorts first
  (plain str comparison, i.e. by code point). The
  result does not depend on source order.
- A reading observed more than MAX_FUTURE_SECONDS after `now` is not
  eligible: it is left out and named in its host's errors as
  `meters.<id>`, so one skewed clock cannot mask the other hosts.
- burn_pct_per_hour and exhausts_before_reset are one host's measurement.
  When the winner has no burn, both come from the freshest other eligible
  reading of the same window (same id, and resets_at the same instant) that has a burn and is
  not stale at `now` (readings without a burn are skipped, not chosen);
  `burn_host` names the host they came from (null when there is no burn).
  exhausts_before_reset is then contract.exhausts() of that burn with the
  winner's own percent and times, never the donor's verdict.
- Two snapshots from the same `host` name are the same counts twice; only the
  one generated last is kept (an exact tie goes to the one whose canonical
  JSON sorts last, so source order never decides).
- reage() re-runs the merge from `_inputs` at the render clock, and ages are
  recomputed from absolute times (observed_at, resets_at, generated_at), so
  reage() is idempotent and a re-aged meter satisfies the
  contract's derived-field rules relative to `now`: expired exactly when
  resets_at <= now, and then carrying only its times; otherwise
  allowance_pct_per_hour = contract.allowance() (null without a reset) and
  exhausts_before_reset = contract.exhausts(), which does not depend on now. Ages are not clamped,
  so they can be slightly negative under clock skew, as the contract allows.
- A meter is stale per contract.is_stale (older than 6 h at `now`). A store
  whose last completed scan is older than 20 minutes, or that was never
  scanned (null age), is stale.
"""
import json
from datetime import datetime, timezone

from .contract import MAX_FUTURE_SECONDS, allowance, exhausts, is_stale, parse_time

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
    elif m.get("used_percent") is not None:  # live; the contract guarantees a percent
        used = m["used_percent"]
        if resets is None:
            m["seconds_to_reset"] = m["allowance_pct_per_hour"] = None
        else:
            left = (resets - now).total_seconds()
            m["seconds_to_reset"] = int(left)
            m["allowance_pct_per_hour"] = round(allowance(used, left, m.get("window_minutes")), 3)
        if observed is not None:
            m["exhausts_before_reset"] = exhausts(used, m.get("burn_pct_per_hour"), observed, resets)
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
    """The view as of `now`. A view made by merge() carries its inputs, so the
    whole merge is decided again at `now`: which reading wins (one tied winner
    may have expired meanwhile), which donor lends a burn (one may have gone
    stale), which readings are too far ahead of the clock, and every age. A
    view without inputs is only re-aged meter by meter."""
    inputs = view.get("_inputs")
    if inputs is not None:
        return _build(inputs["snapshots"], [tuple(e) for e in inputs["errors"]], now)
    v = dict(view)
    v["now"] = format_time(now)
    v["meters"] = [refresh_meter(m, now) for m in view["meters"]]
    v["hosts"] = [refresh_host(h, now) for h in view["hosts"]]
    return v


def _rank(m, now):
    resets = parse_time(m["resets_at"])
    live = not m["expired"] and not (resets is not None and resets <= now)
    used = m["used_percent"]
    return (parse_time(m["observed_at"]), live, -1 if used is None else used,
            resets or datetime.min.replace(tzinfo=timezone.utc))


def _pick_meters(readings, now):
    """readings: eligible meter dicts with `host` -> {id: winner}."""
    by_id = {}
    for m in readings:
        by_id.setdefault(m["id"], []).append(m)
    winners = {}
    for mid, group in by_id.items():
        group.sort(key=lambda m: m["host"])  # max() keeps the first of equals: the first name
        chosen = max(group, key=lambda m: _rank(m, now))
        best = dict(chosen, burn_host=chosen["host"] if chosen["burn_pct_per_hour"] is not None else None)
        resets = parse_time(best["resets_at"])
        if best["burn_pct_per_hour"] is None and resets is not None:
            # freshest other reading of the same window (same instant, however
            # written) that has a burn and is not stale; equal ages go to the
            # host whose name sorts first. The winner itself has no burn.
            donors = [m for m in group if m["burn_pct_per_hour"] is not None
                      and parse_time(m["resets_at"]) == resets
                      and not is_stale(parse_time(m["observed_at"]), now)]
            if donors:
                d = max(donors, key=lambda m: parse_time(m["observed_at"]))
                best.update(burn_pct_per_hour=d["burn_pct_per_hour"], burn_host=d["host"],
                            exhausts_before_reset=exhausts(
                                best["used_percent"], d["burn_pct_per_hour"],
                                parse_time(best["observed_at"]), resets)
                            if best["used_percent"] is not None else None)
        winners[mid] = best
    return winners


def _canonical(snap):
    return json.dumps(snap, sort_keys=True)


def merge(snapshots, errors, now):
    """snapshots: validated quota-snapshot/1 dicts; errors: (spec, reason) pairs
    for sources that failed; now: aware datetime. Returns the view, which keeps
    its inputs under `_inputs` so that reage() can decide again later."""
    by_host = {}
    for snap in snapshots:
        prev = by_host.get(snap["host"])
        if prev is None:
            by_host[snap["host"]] = snap
            continue
        new_t, old_t = parse_time(snap["generated_at"]), parse_time(prev["generated_at"])
        # the later generation wins; an exact tie is broken by content, not order
        if new_t > old_t or (new_t == old_t and _canonical(snap) > _canonical(prev)):
            by_host[snap["host"]] = snap
    return _build([by_host[h] for h in sorted(by_host)], list(errors), now)


def _build(snapshots, errors, now):
    hosts, readings, dropped, seats, projects, incidents = [], [], [], [], [], []
    for snap in snapshots:
        name = snap["host"]
        host_errors = dict(snap["errors"])
        for m in snap["meters"]:
            ahead = (parse_time(m["observed_at"]) - now).total_seconds()
            if ahead > MAX_FUTURE_SECONDS:  # unrounded: 300.4 s ahead is not eligible
                host_errors[f"meters.{m['id']}"] = (
                    f"observed {ahead:.0f}s ahead of this frontend's clock; not used")
                dropped.append({"host": name, "id": m["id"], "provider": m["provider"]})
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

    meters = _pick_meters(readings, now)
    view = {
        "view": "quotawatch-view",
        "now": format_time(now),
        "cached_share_scope": "host",
        "hosts": hosts,
        "failed": [{"source": spec, "reason": reason} for spec, reason in errors],
        "meters": [refresh_meter(meters[k], now) for k in sorted(meters)],
        "dropped": dropped,
        "seats": sorted(seats, key=lambda s: -s["cached_per_hour"]),
        "projects": sorted(projects, key=lambda p: -p["cached_per_hour"]),
        "incidents": incidents,
        "_inputs": {"snapshots": snapshots, "errors": [list(e) for e in errors]},
    }
    view["hosts"] = [refresh_host(h, now) for h in hosts]
    return view


def utcnow():
    return datetime.now(timezone.utc)

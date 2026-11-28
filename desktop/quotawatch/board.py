"""The terminal budget view (docs/specs/quota-service.md, "The budget view").

Sections: one header per host (time since the last completed scan, posture,
then per provider live seats / seats and cached tokens per hour), failed
sources, the meter table (LEFT/h marked `*` with a footnote when
contract.allowance's floor is in effect), projects with their seats beneath,
then incidents not shown on a seat (open ones whose session left the window,
and those recovered in the last 24 hours). A part named in the snapshot's
`errors` (top-level key, optional detail: `meters.anthropic`, `seats.panes`)
is shown as "PART unavailable: reason" in the section it empties; parts with
no section of their own are listed under the host header.

Limits keep a large host glanceable: by default the top 12 projects by
cached tokens and, per project, its top 3 seats, each followed by a count of
what was left out; sub-agents sit indented under their parent seat, limited
the same way. A seat with an open incident (or a parent of one) and a
project holding one are always shown.

render() never raises on null fields, clips every line to `width`
characters, and emits ANSI colour only when color=True (whole lines: red for
>= 90% used or exhausting, yellow for >= 75%, dim for idle seats and
expired or stale meters).
"""
from . import merge
from .bar import duration, percent
from .contract import ALLOWANCE_FLOOR, parse_time

DASH = "–"
STYLES = {"red": "\x1b[31m", "yellow": "\x1b[33m", "dim": "\x1b[2m"}
RESET = "\x1b[0m"


def human(n):
    """58.0M, 190k, 950; DASH for None."""
    if n is None:
        return DASH
    if n >= 1e9:
        return f"{n / 1e9:.1f}G"
    if n >= 1e6:
        return f"{n / 1e6:.1f}M"
    if n >= 1e3:
        return f"{n / 1e3:.0f}k"
    return f"{n:.0f}"


def _num(v, fmt):
    return DASH if v is None else format(v, fmt)


def _pct(share):
    return DASH if share is None else f"{share * 100:.0f}%"


def _model(m):
    m = m or ""
    return m[len("claude-"):] if m.startswith("claude-") else m


def _fit(text, n):
    return text[:n].ljust(n)


# error parts shown in a section of their own; the rest (e.g. store) go under the host header
SECTIONS = {"meters": "meters", "seats": "seats", "projects": "seats", "incidents": "incidents"}


def _top(part):
    return part.split(".", 1)[0]


def _unavailable(view, top, multi):
    """'part unavailable: reason' for every host error whose top-level key is `top`."""
    lines = []
    for h in view["hosts"]:
        for part, reason in sorted((h.get("errors") or {}).items()):
            if SECTIONS.get(_top(part)) == top:
                row = f"  {part} unavailable: {reason}"
                lines.append((row + (f"  @{h.get('host')}" if multi else ""), "yellow"))
    return lines


def _host_lines(h, totals=()):
    age = duration(h.get("store_age_seconds"))
    store = f"last scan {age} ago" if age else "never scanned"
    if h.get("scanned") is False:
        store += " (read without scanning)"
    errors = h.get("errors") or {}
    p = h.get("posture")
    if "posture" in errors:
        posture = f"posture unavailable: {errors['posture']}"
    elif isinstance(p, dict):  # the spec lets a frontend show provider, reason, gated and staleness.stale
        posture = f"prefer {p.get('provider') or '?'}"
        if p.get("reason"):
            posture += f" ({p.get('reason')})"
        gated = p.get("gated")
        gated = [k for k, v in sorted(gated.items()) if v is True] if isinstance(gated, dict) else []
        if gated:
            posture += " · gated " + ", ".join(gated)
        staleness = p.get("staleness")
        if isinstance(staleness, dict) and staleness.get("stale") is True:
            posture += " (stale evidence)"
    else:
        posture = "posture unavailable"
    lines = [(f"{h.get('host')} · {store} · {posture}", "yellow" if h.get("store_stale") else None)]
    if totals:
        lines.append(("  " + " · ".join(totals), None))
    for part, reason in sorted(errors.items()):
        if part != "posture" and _top(part) not in SECTIONS:
            lines.append((f"  {part} unavailable: {reason}", "yellow"))
    return lines


def _meter_lines(view, multi):
    lines = [(f"{'METER':<15} {'USED':>5} {'LEFT/h':>7} {'BURN/h':>7} {'RESETS':>8} {'SEEN':>6}", None)]
    notes = []
    for m in view["meters"]:
        used = m.get("used_percent")
        flags = []
        if m.get("exhausts_before_reset"):
            flags.append("! exhausts before reset")
        if m.get("expired"):
            flags.append("expired")
        if m.get("stale"):
            flags.append("stale")
        if m.get("burn_host") and m.get("burn_host") != m.get("host"):
            flags.append(f"burn from {m['burn_host']}")
        if multi:
            flags.append(f"via {m.get('host')}")
        left = _num(m.get("allowance_pct_per_hour"), ".1f")
        if _floored(m):
            left += "*"
            hours = m["seconds_to_reset"] / 3600
            notes.append((f"* allowance floored: {percent(100 - used)} left over {hours:.1f}h "
                          f"({(100 - used) / hours:.1f}/h), {m.get('label') or m.get('id')}", None))
        row = (f"{_fit(m.get('label') or m.get('id') or '?', 15)} "
               f"{DASH if used is None else percent(used):>5} "
               f"{left:>7} "
               f"{_num(m.get('burn_pct_per_hour'), '.1f'):>7} "
               f"{duration(m.get('seconds_to_reset')) or DASH:>8} "
               f"{duration(m.get('age_seconds')) or DASH:>6}")
        if flags:
            row += "   " + "  ".join(flags)
        if m.get("expired") or m.get("stale"):
            style = "dim"
        elif (used or 0) >= 90 or m.get("exhausts_before_reset"):
            style = "red"
        elif (used or 0) >= 75:
            style = "yellow"
        else:
            style = None
        lines.append((row.rstrip(), style))
    return lines + notes


def _floored(m):
    """True when contract.allowance spread the percent left over its floor
    (ALLOWANCE_FLOOR of the window, one minute when the window is unknown)
    rather than over the real time to reset, so LEFT/h understates it."""
    left, used = m.get("seconds_to_reset"), m.get("used_percent")
    if m.get("expired") or left is None or used is None or left <= 0 or used >= 100:
        return False
    window = m.get("window_minutes")
    floor = ALLOWANCE_FLOOR * window * 60 if window else 60
    return left < floor


def _row(name, pane, model, turns, cached, ctx, share):
    return (f"{_fit(name, 24)} {pane:>5}  {_fit(model, 12)} {turns:>7} {cached:>8} {ctx:>5} {share:>5}")


def _seat_name(seat):
    """The worktree minus a '<project>-' prefix ('webapp-lane-a' -> 'lane-a').
    A worktree equal to the project, 'master', 'main', or one that would be
    left empty renders as itself; a sub-agent shown without its parent adds
    '/<agent>'."""
    name = seat.get("worktree") or "?"
    prefix = f"{seat.get('project')}-"
    if name.startswith(prefix) and len(name) > len(prefix):
        name = name[len(prefix):]
    session = seat.get("session") or ""
    if "/" in session:
        name += "/" + session.split("/", 1)[1]
    return name


def _seat_row(s, label):
    row = _row(label, s.get("pane") or "", _model(s.get("model")),
               _num(s.get("turns_per_hour"), ".0f"), human(s.get("cached_per_hour")),
               human(s.get("avg_context")), _pct(s.get("cached_share")))
    flags = []
    if s.get("incidents"):
        flags.append("! " + " ".join(s["incidents"]))
    if not s.get("live"):
        flags.append("(idle)")
    if flags:
        row += "  " + "  ".join(flags)
    return row, "red" if s.get("incidents") else (None if s.get("live") else "dim")


def _families(seats):
    """[(seat, [sub-agent seats])] in the given order. A sub-agent ('parent/agent')
    goes under its parent when the parent is among `seats`, else stands alone."""
    sessions = {s.get("session") for s in seats}
    children, tops = {}, []
    for s in seats:
        parent, sep, _ = (s.get("session") or "").partition("/")
        if sep and parent in sessions:
            children.setdefault(parent, []).append(s)
        else:
            tops.append(s)
    return [(t, children.get(t.get("session"), [])) for t in tops]


def _limit(items, limit, flagged):
    """(shown, hidden): the first `limit` items (0 = all) plus every flagged one."""
    keep = [not limit or i < limit or flagged(x) for i, x in enumerate(items)]
    return ([x for x, k in zip(items, keep) if k], [x for x, k in zip(items, keep) if not k])


def _project_lines(view, multi, seat_limit=3, project_limit=12, only=None):
    lines = [(_row("PROJECT/SEAT", "PANE", "MODEL", "TURNS/h", "CACHED/h", "CTX", "SHARE"), None)]
    seats = list(view["seats"])
    groups = []
    for p in view["projects"]:
        key = (p.get("host"), p.get("project"), p.get("provider"))
        mine = [s for s in seats if (s.get("host"), s.get("project"), s.get("provider")) == key]
        seats = [s for s in seats if (s.get("host"), s.get("project"), s.get("provider")) != key]
        if not only or p.get("project") in only:
            groups.append((p, mine))
    # Seats whose project has no row: one '(unlisted) <project>' heading per project
    # (and host and provider), matched by the seat's own project under a filter.
    unlisted = {}
    for x in seats:
        if not only or x.get("project") in only:
            unlisted.setdefault((x.get("host"), x.get("project"), x.get("provider")), []).append(x)
    for (host, project, provider), mine in sorted(
            unlisted.items(), key=lambda kv: -sum(x.get("cached_per_hour") or 0 for x in kv[1])):
        groups.append(({"_unlisted": True, "project": project, "host": host, "provider": provider,
                        "turns_per_hour": sum(x.get("turns_per_hour") or 0 for x in mine),
                        "cached_per_hour": sum(x.get("cached_per_hour") or 0 for x in mine)}, mine))
    # listed and '(unlisted)' rows compete on equal terms (an unlisted row's total
    # is the sum of its seats) before the limit applies
    groups.sort(key=lambda g: -(g[0].get("cached_per_hour") or 0))
    if only:
        seat_limit = project_limit = 0  # a filter shows every named project and all its seats
    shown, hidden = _limit(groups, project_limit, lambda g: any(s.get("incidents") for s in g[1]))
    for proj, mine in shown:
        name = proj.get("project") or "?"
        if proj.get("_unlisted"):
            name = f"(unlisted) {name}"
        if multi and proj.get("host"):
            name += f"@{proj['host']}"
        lines.append((_row(name, "", proj.get("provider") or "", _num(proj.get("turns_per_hour"), ".0f"),
                           human(proj.get("cached_per_hour")), "", _pct(proj.get("cached_share"))).rstrip(),
                      None))
        flagged = lambda fam: bool(fam[0].get("incidents")) or any(c.get("incidents") for c in fam[1])
        tops, gone = _limit(_families(mine), seat_limit, flagged)
        missed = [s for top, kids in gone for s in [top] + kids]
        for top, kids in tops:
            # under an '(unlisted)' heading the project is not on the line above: keep the full name
            label = (top.get("worktree") or "?") if proj.get("_unlisted") else _seat_name(top)
            if proj.get("_unlisted") and "/" in (top.get("session") or ""):
                label += "/" + top["session"].split("/", 1)[1]
            lines.append(_seat_row(top, "  " + label))
            kids_shown, kids_gone = _limit(kids, seat_limit, lambda c: bool(c.get("incidents")))
            for kid in kids_shown:
                lines.append(_seat_row(kid, "    " + (kid.get("session") or "").split("/", 1)[1]))
            missed += kids_gone
        if missed:
            live = sum(1 for s in missed if s.get("live"))
            lines.append((f"  … {len(missed)} more seats ({live} live)", "dim"))
    if hidden:
        lines.append((f"… {len(hidden)} more projects", "dim"))
    return lines


def _totals(view, host):
    """Per provider on `host`: live seats / seats and cached tokens per hour."""
    acc = {}
    for s in view["seats"]:
        if s.get("host") == host:
            t = acc.setdefault(s.get("provider") or "?", [0, 0, 0])
            t[0] += 1 if s.get("live") else 0
            t[1] += 1
            t[2] += s.get("cached_per_hour") or 0
    return [f"{p} {live}/{n} live, {human(c)} cached/h"
            for p, (live, n, c) in sorted(acc.items(), key=lambda kv: (-kv[1][2], kv[0]))]


def _incident_lines(view, now, multi, only=None):
    shown = {(s.get("host"), s.get("session")) for s in view["seats"] if s.get("incidents")}
    rows = []
    for i in view["incidents"]:
        if only and i.get("project") not in only:
            continue
        if i.get("phase") == "breach":
            if (i.get("host"), i.get("session")) in shown:
                continue
            when, style = f"open since {duration(_ago(now, i.get('since'))) or '?'}", "red"
        else:
            ago = _ago(now, i.get("recovered"))
            if ago is not None and ago > 86400:
                continue
            when, style = f"recovered {duration(ago) or '?'} ago", "dim"
        where = " ".join(x for x in (i.get("project"), _model(i.get("model")), i.get("pane")) if x)
        row = f"  {i.get('condition') or '?':<8} {where or '?'}  {i.get('detail') or ''}  {when}"
        if multi:
            row += f"  @{i.get('host')}"
        rows.append((row, style))
    return rows


def _ago(now, t):
    dt = parse_time(t)
    return None if dt is None else max(0, int((now - dt).total_seconds()))


def render(view, now, width=120, color=False, seats=3, projects=12, only=None):
    """seats: seats shown per project (and sub-agents per parent), 0 = all;
    projects: project rows shown, 0 = all; only: project names to show (then
    every seat of them, and only their incidents). Seats with open incidents are never hidden."""
    view = merge.reage(view, now)
    multi = len(view["hosts"]) > 1
    lines = []
    for h in view["hosts"]:
        lines += _host_lines(h, _totals(view, h.get("host")))
    for f in view["failed"]:
        lines.append((f"{f.get('source')} · FAILED: {f.get('reason')}", "red"))
    if not view["hosts"] and not view["failed"]:
        lines.append(("no sources", "yellow"))
    missing = {top: _unavailable(view, top, multi) for top in ("meters", "seats", "incidents")}
    if view["meters"] or missing["meters"]:
        lines += _meter_lines(view, multi) + missing["meters"]
    if view["projects"] or view["seats"] or missing["seats"]:
        lines += _project_lines(view, multi, seats, projects, only) + missing["seats"]
    incidents = _incident_lines(view, now, multi, only)
    if incidents or missing["incidents"]:
        lines += [("INCIDENTS", None)] + incidents + missing["incidents"]
    width = max(1, int(width))
    out = []
    for text, style in lines:
        text = text[:width]
        out.append(f"{STYLES[style]}{text}{RESET}" if color and style else text)
    return "\n".join(out)

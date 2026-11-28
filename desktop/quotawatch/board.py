"""The terminal budget view (docs/specs/quota-service.md, "The budget view").

Sections: one header per host (time since the last completed scan, posture),
failed sources, the meter table, projects with their seats beneath,
then incidents not shown on a seat (open ones whose session left the window,
and those recovered in the last 24 hours). A part named in the snapshot's
`errors` (top-level key, optional detail: `meters.anthropic`, `seats.panes`)
is shown as "PART unavailable: reason" in the section it empties; parts with
no section of their own are listed under the host header.

render() never raises on null fields, clips every line to `width`
characters, and emits ANSI colour only when color=True (whole lines: red for
>= 90% used or exhausting, yellow for >= 75%, dim for idle seats and
expired or stale meters).
"""
from . import merge
from .bar import duration, percent
from .contract import parse_time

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


def _host_lines(h):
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
    for part, reason in sorted(errors.items()):
        if part != "posture" and _top(part) not in SECTIONS:
            lines.append((f"  {part} unavailable: {reason}", "yellow"))
    return lines


def _meter_lines(view, multi):
    lines = [(f"{'METER':<15} {'USED':>5} {'LEFT/h':>7} {'BURN/h':>7} {'RESETS':>8} {'SEEN':>6}", None)]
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
        row = (f"{_fit(m.get('label') or m.get('id') or '?', 15)} "
               f"{DASH if used is None else percent(used):>5} "
               f"{_num(m.get('allowance_pct_per_hour'), '.1f'):>7} "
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
    return lines


def _row(name, pane, model, turns, cached, ctx, share):
    return (f"{_fit(name, 24)} {pane:>5}  {_fit(model, 12)} {turns:>7} {cached:>8} {ctx:>5} {share:>5}")


def _seat_name(seat):
    """The worktree minus a '<project>-' prefix ('webapp-lane-a' -> 'lane-a').
    A worktree equal to the project, 'master', 'main', or one that would be
    left empty renders as itself; a subagent adds '/<agent>'."""
    name = seat.get("worktree") or "?"
    prefix = f"{seat.get('project')}-"
    if name.startswith(prefix) and len(name) > len(prefix):
        name = name[len(prefix):]
    session = seat.get("session") or ""
    if "/" in session:
        name += "/" + session.split("/", 1)[1]
    return name


def _project_lines(view, multi):
    lines = [(_row("PROJECT/SEAT", "PANE", "MODEL", "TURNS/h", "CACHED/h", "CTX", "SHARE"), None)]
    seats = list(view["seats"])
    groups = [(p, lambda s, p=p: (s.get("host"), s.get("project"), s.get("provider"))
               == (p.get("host"), p.get("project"), p.get("provider")))
              for p in view["projects"]]
    groups.append(({"project": "(unlisted)"}, lambda s: True))
    for proj, owns in groups:
        mine = [s for s in seats if owns(s)]
        seats = [s for s in seats if not owns(s)]
        if proj.get("project") == "(unlisted)" and not mine:
            continue
        name = proj.get("project") or "?"
        if multi and proj.get("host"):
            name += f"@{proj['host']}"
        lines.append((_row(name, "", proj.get("provider") or "", _num(proj.get("turns_per_hour"), ".0f"),
                           human(proj.get("cached_per_hour")), "", _pct(proj.get("cached_share"))).rstrip(),
                      None))
        for s in mine:
            row = _row("  " + _seat_name(s), s.get("pane") or "", _model(s.get("model")),
                       _num(s.get("turns_per_hour"), ".0f"), human(s.get("cached_per_hour")),
                       human(s.get("avg_context")), _pct(s.get("cached_share")))
            flags = []
            if s.get("incidents"):
                flags.append("! " + " ".join(s["incidents"]))
            if not s.get("live"):
                flags.append("(idle)")
            if flags:
                row += "  " + "  ".join(flags)
            style = "red" if s.get("incidents") else (None if s.get("live") else "dim")
            lines.append((row, style))
    return lines


def _incident_lines(view, now, multi):
    shown = {(s.get("host"), s.get("session")) for s in view["seats"] if s.get("incidents")}
    rows = []
    for i in view["incidents"]:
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


def render(view, now, width=120, color=False):
    view = merge.reage(view, now)
    multi = len(view["hosts"]) > 1
    lines = []
    for h in view["hosts"]:
        lines += _host_lines(h)
    for f in view["failed"]:
        lines.append((f"{f.get('source')} · FAILED: {f.get('reason')}", "red"))
    if not view["hosts"] and not view["failed"]:
        lines.append(("no sources", "yellow"))
    missing = {top: _unavailable(view, top, multi) for top in ("meters", "seats", "incidents")}
    if view["meters"] or missing["meters"]:
        lines += _meter_lines(view, multi) + missing["meters"]
    if view["projects"] or view["seats"] or missing["seats"]:
        lines += _project_lines(view, multi) + missing["seats"]
    incidents = _incident_lines(view, now, multi)
    if incidents or missing["incidents"]:
        lines += [("INCIDENTS", None)] + incidents + missing["incidents"]
    width = max(1, int(width))
    out = []
    for text, style in lines:
        text = text[:width]
        out.append(f"{STYLES[style]}{text}{RESET}" if color and style else text)
    return "\n".join(out)

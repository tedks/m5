"""The i3status segment: one short line of plain text.

  C 5h 91% 2h00m · X wk 15% 5d18h · G 3p 100% 3d13h !2 ~ Sat 08:00

Per provider (C anthropic, X openai, G google; github meters are not shown)
the tightest fresh meter: the highest used_percent among meters that are not
expired and not stale (contract.is_stale: older than 6 hours). Scoped meters
(contract.is_scoped: more than two id components) take part only by being
strictly tighter; on a tie the account-wide window is shown. The window name
is the meter label minus its first word ("Claude 5h" -> "5h"), else derived
from window_minutes. Percents round half up (90.5 -> 91), like the BLE lines.

`<letter> ?` replaces the reading when no host supplies a fresh (not
expired, not stale) account-wide meter for that provider and it has meters
or trouble: its readings are all expired or stale, a host names
`meters.<provider>` in its errors (the reader failed), or a reading was
dropped as too far ahead of the clock. A scoped meter never stands in for a
missing account-wide one. When another host does supply a fresh
account-wide reading, that reading is shown (meters are account-wide) and
the failing host's error sets `~`. `!N` counts open (phase breach)
incidents. `~` means a source failed, a host's store is older than 20
minutes (or of unknown age), or a host reported an error in a part the bar
shows: `store`, `meters` (bare or with a provider or meter id, but not
`meters.burn`) or `incidents`. Errors in seats, projects or the posture
appear on the board only. With nothing to
show at all the line is `quota ?` plus those markers.

The line ends with the local weekday and time it was rendered, ` Sat 14:05`
(fixed English weekday names), so a writer that stopped leaves a visibly old
marker behind; only one dead for exactly a week looks current again.
`clock=False` omits it; `tz` fixes the zone, default the local one.

The text is ASCII apart from the middle dot and the ellipsis, has no quotes
or backslashes, and is at most MAX_LEN characters (MAX_LEN, 64). To fit, durations go
first, then whole provider groups from the right (google, then openai, then
anthropic), replaced by one `…`, then the incident count. The `~` marker and
the clock are never dropped, and nothing is cut inside a group.
"""
import math
import os
import tempfile

from . import merge
from .contract import is_scoped

LETTERS = (("anthropic", "C"), ("openai", "X"), ("google", "G"))
MAX_LEN = 64  # about 60: room for every group with durations plus "!N ~ Sat 14:05"
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")  # fixed English, not the locale's
SEP = " · "
YELLOW, RED = "#FFFF00", "#FF0000"


def duration(seconds):
    """42s, 17m, 2h00m, 5d18h; None for None."""
    if seconds is None:
        return None
    s = max(0, int(seconds))
    if s < 60:
        return f"{s}s"
    if s < 3600:
        return f"{s // 60}m"
    if s < 86400:
        return f"{s // 3600}h{s % 3600 // 60:02d}m"
    return f"{s // 86400}d{s % 86400 // 3600:02d}h"


def percent(used):
    """Whole percent rounded half up (the BLE lines use the same rule), e.g. 90.5 -> '91%'."""
    return f"{math.floor(used + 0.5)}%"


def _window(m):
    words = (m.get("label") or "").split(None, 1)
    if len(words) == 2:
        return words[1]
    minutes = m.get("window_minutes")
    if not minutes:
        return ""
    return "wk" if minutes == 10080 else duration(minutes * 60)


def tightest(meters):
    fresh = [m for m in meters
             if not m.get("expired") and m.get("used_percent") is not None and not m.get("stale")]
    if not fresh:
        return None
    return max(fresh, key=lambda m: (m["used_percent"], not is_scoped(m["id"])))


def _troubled(view, provider):
    """Some host names `meters.<provider>` in its errors (its reader failed), or
    a reading of `provider` was dropped as too far ahead of the clock."""
    def names(key):  # meters.<provider>, or with a detail after it (meters.anthropic.statusline)
        return key == f"meters.{provider}" or key.startswith(f"meters.{provider}.")
    return (any(names(k) for h in view["hosts"] for k in (h.get("errors") or {}))
            or any(d.get("provider") == provider for d in view.get("dropped", ())))


def _parts(view):
    """[(text, duration or None, used or None)] per provider that has meters or trouble.

    A provider shows a reading only when some host supplies a fresh (not
    expired, not stale) account-wide one; scoped meters then compete for
    the tightest but never stand in for a missing account-wide reading.
    Otherwise it shows `<letter> ?` when it has meters or trouble at all.
    A failure on one host does not blank a provider another host reports:
    meters are account-wide, and the host's error still sets `~`."""
    parts = []
    for provider, letter in LETTERS:
        ms = [m for m in view["meters"] if m.get("provider") == provider]
        fresh = [m for m in ms if not m.get("expired") and m.get("used_percent") is not None
                 and not m.get("stale")]
        if any(not is_scoped(m["id"]) for m in fresh):
            t = tightest(fresh)
            head = " ".join(x for x in (letter, _window(t), percent(t['used_percent'])) if x)
            parts.append((head, duration(t.get("seconds_to_reset")), t["used_percent"]))
        elif ms or _troubled(view, provider):
            parts.append((f"{letter} ?", None, None))
    return parts


def _markers(view):
    """(incident marker or '', stale marker or '')."""
    open_ = sum(1 for i in view["incidents"] if i.get("phase") == "breach")
    stale = (bool(view["failed"]) or any(h.get("store_stale") for h in view["hosts"])
             or any(_alarming(k) for h in view["hosts"] for k in (h.get("errors") or {})))
    return (f"!{open_}" if open_ else ""), ("~" if stale else "")


def _alarming(key):
    """Errors in the parts the bar shows set '~': store, meters (bare, or with a
    provider or meter id) and incidents. meters.burn (no calibration history,
    normal on a new host), seats*, projects* and posture do not: the board
    shows them, and a marker that never clears would mean nothing."""
    top, _, rest = key.partition(".")
    if top in ("store", "incidents"):
        return True
    return top == "meters" and rest.split(".", 1)[0] != "burn"


def clock_text(now, tz=None):
    """'Sat 14:05': local weekday and time. A writer dead for exactly a whole
    week shows a plausible marker again; that is the stated residual limit."""
    local = now.astimezone(tz)
    return f"{WEEKDAYS[local.weekday()]} {local:%H:%M}"


def _line(groups, cut, incidents, stale, tail, with_durations=False):
    if groups or cut:
        body = SEP.join([f"{h} {d}" if d and with_durations else h for h, d, _ in groups]
                        + (["…"] if cut else []))
    else:
        body = "quota ?"
    return " ".join(x for x in (body, incidents, stale, tail) if x)


def _fit(parts, incidents, stale, tail):
    """Without durations: drop whole groups from the right, then the incident count."""
    for keep in range(len(parts), -1, -1):
        t = _line(parts[:keep], keep < len(parts), incidents, stale, tail)
        if len(t) <= MAX_LEN:
            return t
    return _line([], bool(parts), "", stale, tail)  # '… ~ Sat 14:05' always fits


def segment(view, now, clock=True, tz=None):
    view = merge.reage(view, now)
    parts, (incidents, stale) = _parts(view), _markers(view)
    tail = clock_text(now, tz) if clock else ""
    full = _line(parts, False, incidents, stale, tail, with_durations=True)
    return full if len(full) <= MAX_LEN else _fit(parts, incidents, stale, tail)


def fallback(now, clock=True, tz=None):
    """The line written when nothing could be rendered."""
    return "quota ? ~" + (" " + clock_text(now, tz) if clock else "")


def i3bar_block(view, now, clock=True, tz=None):
    """{full_text, short_text, color}: color None below 75%, yellow from 75%, red from 90%
    of the tightest shown meter. short_text drops durations and then follows the
    same rule as the segment."""
    view = merge.reage(view, now)
    parts, (incidents, stale) = _parts(view), _markers(view)
    used = [u for _, _, u in parts if u is not None]
    top = max(used) if used else None
    color = None if top is None or top < 75 else (RED if top >= 90 else YELLOW)
    tail = clock_text(now, tz) if clock else ""
    return {"full_text": segment(view, now, clock, tz),
            "short_text": _fit(parts, incidents, stale, tail), "color": color}


def write_segment(path, text):
    """Replace `path` atomically with `text` (no trailing newline), mode 0600.

    A missing parent directory is created mode 0700; an existing one is left
    as it is (it may be shared, e.g. /tmp).
    """
    parent = os.path.dirname(os.path.abspath(path))
    if not os.path.isdir(parent):
        os.makedirs(parent, mode=0o700, exist_ok=True)
        os.chmod(parent, 0o700)
    fd, tmp = tempfile.mkstemp(dir=parent, prefix=".quotawatch-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise

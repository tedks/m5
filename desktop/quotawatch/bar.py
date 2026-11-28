"""The i3status segment: one short line of plain text.

  C 5h 91% 2h00m · X wk 15% 5d18h · G 3p 100% 3d13h !2 ~

Per provider (C anthropic, X openai, G google; github meters are not shown)
the tightest fresh meter: the highest used_percent among meters that are not
expired and not stale (contract.is_stale: older than 6 hours). Scoped meters
(contract.is_scoped: more than two id components) take part only by being strictly tighter; on a tie the
account-wide window is shown. The window name is the meter label minus its
first word ("Claude 5h" -> "5h"), else derived from window_minutes.
Percents round half up (90.5 -> 91), like the BLE lines.

`?` replaces the reading when every meter of a provider is expired or stale.
`!N` counts open (phase breach) incidents. `~` means some host's store is
older than 20 minutes (or of unknown age) or some source failed. With nothing
to show at all the line is `quota ?` plus those markers.

The text is ASCII apart from the middle dot, has no quotes or backslashes,
and is at most MAX_LEN characters: durations are dropped first, then the
providers are cut.
"""
import math
import os
import tempfile

from . import merge
from .contract import is_scoped

LETTERS = (("anthropic", "C"), ("openai", "X"), ("google", "G"))
MAX_LEN = 60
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


def _parts(view):
    """[(text, duration or None, used or None)] per provider that has meters."""
    parts = []
    for provider, letter in LETTERS:
        ms = [m for m in view["meters"] if m.get("provider") == provider]
        if not ms:
            continue
        t = tightest(ms)
        if t is None:
            parts.append((f"{letter} ?", None, None))
            continue
        head = " ".join(x for x in (letter, _window(t), percent(t['used_percent'])) if x)
        parts.append((head, duration(t.get("seconds_to_reset")), t["used_percent"]))
    return parts


def _suffix(view):
    open_ = sum(1 for i in view["incidents"] if i.get("phase") == "breach")
    stale = bool(view["failed"]) or any(h.get("store_stale") for h in view["hosts"])
    return (f" !{open_}" if open_ else "") + (" ~" if stale else "")


def _text(parts, suffix, with_durations):
    if not parts:
        return "quota ?" + suffix
    return SEP.join(f"{h} {d}" if d and with_durations else h for h, d, _ in parts) + suffix


def segment(view, now):
    view = merge.reage(view, now)
    parts, suffix = _parts(view), _suffix(view)
    text = _text(parts, suffix, True)
    if len(text) > MAX_LEN:
        text = _text(parts, suffix, False)
    if len(text) > MAX_LEN:
        text = text[:MAX_LEN - len(suffix)].rstrip(" ·") + suffix
    return text


def i3bar_block(view, now):
    """{full_text, short_text, color}: color None below 75%, yellow from 75%, red from 90%
    of the tightest shown meter."""
    view = merge.reage(view, now)
    parts, suffix = _parts(view), _suffix(view)
    used = [u for _, _, u in parts if u is not None]
    top = max(used) if used else None
    color = None if top is None or top < 75 else (RED if top >= 90 else YELLOW)
    short = _text(parts, suffix, False)
    return {"full_text": segment(view, now), "short_text": short[:MAX_LEN], "color": color}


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

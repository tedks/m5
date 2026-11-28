"""Linux scraper: a logged-in usage page's own JSON in, a quota-observation/1 out.

Standard library only at import time. The pieces, in the order data flows:

  fetch    a Fetcher returns (decoded usage JSON body, when it was seen). The only
           real one is scrape_webkit.WebKitFetcher, which needs a display; every
           decision it makes (URL patterns, hook script, login detection, timeout)
           lives here as pure code so it can be tested without one.
  parse    claude_observation / codex_observation turn the body into a document
           that passes contract.validate_observation. Only percentages, window
           lengths and reset times leave them: no plan names, dollar amounts,
           org or account ids, emails.
  deliver  stdout, `token-usage observe` on stdin, or POST /v1/observations on
           the quota service's Unix socket.

The scraper holds no numbers of its own: it never stores a reading.

Mapping, Claude (GET claude.ai/api/organizations/<org>/usage):
  limits[] kind "session" percent/resets_at    -> anthropic.five_hour (300 min);
                                                  else five_hour.utilization/resets_at
  limits[] kind "weekly_all" percent/resets_at -> anthropic.seven_day (10080 min);
                                                  else seven_day.utilization/resets_at
  (limits[] first, as ClaudeScraper.kt apiValues does: two parsers of one page
  must not disagree. The legacy object fills in only when no limits[] entry of
  that kind has a readable percent. Percent and reset always come from the same
  entry, never one from each.)
  limits[] kind "weekly_scoped", scope.model.display_name set, scope.surface null
                                         -> anthropic.seven_day.model.<slug> (10080 min)

Mapping, Codex (GET chatgpt.com/backend-api/wham/usage; the body, or its
rate_limit object alone as in the recorded fixture):
  a window with limit_window_seconds 604800 -> openai (10080 min)
  a window with limit_window_seconds 18000  -> openai.secondary (300 min)
  by window length, never by position; reset_at is Unix seconds. A window
  that fits neither length is dropped, as the spec requires of every reader.

A reading that cannot be read is dropped, never clamped or guessed: a percent
that is not a finite number in 0..100, a window of unknown length, a scoped
limit with no model name, a model name seen under two spellings, a reset time
that is present but unreadable, a reset not after observed_at (the page shows a
window that has already reset), and a reset more than one window (+300 s) after
observed_at (the classic seconds-for-milliseconds or time-zone slip). The
contract rejects a whole document for any one of the last two, so they are
checked per reading and the rest still go out. Each drop is named, by meter id
or response field and a fixed reason, in the optional `dropped` list the
parsers append to; nothing from the body but the id is in it. An absent or null
reset is not a drop: the meter goes out with resets_at null.
"""
import argparse
import http.client
import json
import math
import os
import re
import socket
import stat
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from . import contract

SERVICES = ("claude", "codex")

# ScrapeError reasons. A caller can branch on these; the message is for people.
NOT_USAGE = "not_usage"          # logged out, an error body, or some other JSON
SHAPE_CHANGED = "shape_changed"  # the usage JSON, but nothing in it could be read
EXPIRED = "expired"              # readings found, but every one is past its reset
LOGGED_OUT = "logged_out"        # the fetch landed on a login page or got 401/403
AMBIGUOUS = "ambiguous"          # the page loaded usage from two different paths
TIMEOUT = "timeout"              # no usage response before the deadline
FETCH_FAILED = "fetch_failed"    # the page failed to load, or no display
DELIVERY_FAILED = "delivery_failed"


class ScrapeError(Exception):
    """A scrape step failed. `reason` is one of the constants above."""

    def __init__(self, reason, message):
        super().__init__(f"{reason}: {message}")
        self.reason = reason
        self.message = message


# ---------------------------------------------------------------- helpers

def _pct(v):
    """A used percent, or None. Booleans are not numbers; out of range is absent."""
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    if not math.isfinite(v) or not 0 <= v <= 100:
        return None
    return v


def _iso(dt):
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _observed(observed_at):
    """observed_at as a contract TIME string. Accepts an aware datetime or a TIME."""
    if isinstance(observed_at, datetime):
        if observed_at.tzinfo is None:
            raise ValueError("observed_at must be timezone-aware")
        return _iso(observed_at)
    if contract.parse_time(observed_at) is None:
        raise ValueError(f"observed_at is not a contract TIME: {observed_at!r}")
    return observed_at


BAD_RESET = object()  # a reset time was given but cannot be read: the reading is dropped


def _iso_reset(v):
    """An ISO-8601 reset time with an offset as a contract TIME; None if absent, else BAD_RESET."""
    if v is None:
        return None
    if not isinstance(v, str):
        return BAD_RESET
    try:
        dt = datetime.fromisoformat(v)
    except ValueError:
        return BAD_RESET
    if dt.tzinfo is None:
        return BAD_RESET  # a reset with no zone is not a time we can state
    return _iso(dt)


def _unix_reset(v):
    """Unix seconds as a contract TIME; None if absent, else BAD_RESET."""
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or v <= 0:
        return BAD_RESET
    try:
        return _iso(datetime.fromtimestamp(v, timezone.utc))
    except (OverflowError, OSError, ValueError):
        return BAD_RESET


def _integral(v):
    """v as an int when it is an integral JSON number (604800 or 604800.0), else None."""
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        return None
    return int(v) if v == int(v) else None


def model_slug(display_name):
    """`Claude Opus 4.5` -> `claude_opus_4_5`; '' when nothing usable is left."""
    return re.sub(r"[^a-z0-9]+", "_", display_name.lower()).strip("_")


MAX_METERS = 32  # contract.OBSERVATION_TOP: an observation carries at most 32 meters
PAST_RESET = "reset is not after observed_at"
FAR_RESET = "reset is more than one window after observed_at (a units or time-zone slip?)"
UNREADABLE_RESET = "reset time given but unreadable"


def _unusable(source, observed, obs_dt, m):
    """Why the contract would reject a document for this one reading, or None."""
    if m["resets_at"] is BAD_RESET:
        return UNREADABLE_RESET
    if m["resets_at"] is not None:
        resets = contract.parse_time(m["resets_at"])
        if resets <= obs_dt:
            return PAST_RESET
        window = contract.fixed_window(m["id"]) or m["window_minutes"]
        if window is not None and resets > obs_dt + timedelta(
                minutes=window, seconds=contract.MAX_FUTURE_SECONDS):
            return FAR_RESET
    # Backstop: whatever else the contract checks per meter, checked on this meter alone.
    try:
        contract.validate_observation({"schema": contract.OBSERVATION, "source": source,
                                       "observed_at": observed, "meters": [m]}, now=obs_dt)
    except ValueError as e:
        return "contract: " + str(e).split(": ", 1)[-1][:120]
    return None


def _finish(source, observed, meters, what, dropped):
    """Drop each reading the contract would refuse, naming why; build and validate the rest."""
    if not contract.SOURCE_ID.match(source if isinstance(source, str) else ""):
        raise ValueError(f"source must match {contract.SOURCE_ID.pattern}")
    obs_dt = contract.parse_time(observed)
    live, reasons = [], []
    for m in meters:
        why = _unusable(source, observed, obs_dt, m)
        if why is None:
            live.append(m)
        else:
            reasons.append(why)
            dropped.append(f"{m['id']}: {why}")
    for m in live[MAX_METERS:]:
        dropped.append(f"{m['id']}: over the {MAX_METERS}-meter limit of one observation")
    live = live[:MAX_METERS]
    if not live:
        if reasons and all(r == PAST_RESET for r in reasons):
            raise ScrapeError(EXPIRED, f"{what}: every reading is past its reset time")
        raise ScrapeError(SHAPE_CHANGED, f"{what}: no usable reading ({'; '.join(sorted(set(reasons)))})")
    doc = {"schema": contract.OBSERVATION, "source": source, "observed_at": observed, "meters": live}
    # now=observed: this checks shape only; freshness is the service's call at ingest.
    return contract.validate_observation(doc, now=obs_dt)


def _meter(mid, used, window, resets):
    return {"id": mid, "used_percent": used, "window_minutes": window, "resets_at": resets}


# ---------------------------------------------------------------- Claude

_CLAUDE_KEYS = ("limits", "five_hour", "seven_day")


def claude_observation(body, observed_at, source="linux-scrape.claude", dropped=None):
    """The Claude usage JSON as a quota-observation/1. Raises ScrapeError if no meter.

    dropped, when a list, gets one "id: reason" string per reading left out.
    """
    dropped = [] if dropped is None else dropped
    observed = _observed(observed_at)
    if not isinstance(body, dict) or not any(k in body for k in _CLAUDE_KEYS):
        raise ScrapeError(NOT_USAGE, "not the Claude usage JSON (logged out, or an error body)")

    limits = body.get("limits")
    limits = [l for l in limits if isinstance(l, dict)] if isinstance(limits, list) else []

    def window(key):
        w = body.get(key)
        if not isinstance(w, dict):
            return None
        used = _pct(w.get("utilization"))
        return None if used is None else (used, _iso_reset(w.get("resets_at")))

    def first_limit(kind):
        for l in limits:
            if l.get("kind") == kind:
                used = _pct(l.get("percent"))
                if used is not None:
                    return used, _iso_reset(l.get("resets_at"))
        return None

    meters = []
    for mid, key, kind, minutes in (("anthropic.five_hour", "five_hour", "session", 300),
                                    ("anthropic.seven_day", "seven_day", "weekly_all", 10080)):
        got = first_limit(kind) or window(key)
        if got:
            meters.append(_meter(mid, got[0], minutes, got[1]))

    # Per-model weekly limits. A slug reached from two different spellings is
    # omitted (whose number would it be?); the same spelling twice keeps the first.
    first, spellings, order = {}, {}, []
    for l in limits:
        if l.get("kind") != "weekly_scoped":
            continue
        scope = l.get("scope")
        if not isinstance(scope, dict) or scope.get("surface") is not None:
            continue  # a model-and-product limit is a different quota
        model = scope.get("model")
        name = model.get("display_name") if isinstance(model, dict) else None
        if not isinstance(name, str):
            continue
        slug = model_slug(name)
        used = _pct(l.get("percent"))
        if not slug or used is None:
            continue
        spellings.setdefault(slug, set()).add(" ".join(name.split()).lower())
        if slug not in first:
            first[slug] = (used, _iso_reset(l.get("resets_at")))
            order.append(slug)
    for slug in order:
        mid = f"anthropic.seven_day.model.{slug}"
        if len(spellings[slug]) == 1:
            used, resets = first[slug]
            meters.append(_meter(mid, used, 10080, resets))
        else:
            dropped.append(f"{mid}: model name given under {len(spellings[slug])} spellings")

    if not meters:
        raise ScrapeError(SHAPE_CHANGED, "Claude usage JSON has no readable percent "
                                         "(five_hour, seven_day, limits[])")
    return _finish(source, observed, meters, "Claude usage JSON", dropped)


# ---------------------------------------------------------------- Codex

_CODEX_WINDOWS = ("primary_window", "secondary_window")
_CODEX_IDS = {604800: "openai", 18000: "openai.secondary"}


def codex_observation(body, observed_at, source="linux-scrape.codex", dropped=None):
    """The Codex wham/usage JSON (or its rate_limit object) as a quota-observation/1.

    dropped, when a list, gets one "id or field: reason" string per reading left out.
    """
    dropped = [] if dropped is None else dropped
    observed = _observed(observed_at)
    if not isinstance(body, dict):
        raise ScrapeError(NOT_USAGE, "not the Codex usage JSON")
    if "rate_limit" in body:
        rl = body["rate_limit"]
        if rl is not None and not isinstance(rl, dict):
            raise ScrapeError(SHAPE_CHANGED, "Codex usage JSON: rate_limit is not an object")
        rl = rl or {}
    elif any(k in body for k in _CODEX_WINDOWS):
        rl = body
    else:
        raise ScrapeError(NOT_USAGE, "not the Codex usage JSON (logged out, or an error body)")

    meters, seen = [], set()
    for key in _CODEX_WINDOWS:
        w = rl.get(key)
        if not isinstance(w, dict):
            continue
        seconds = _integral(w.get("limit_window_seconds"))
        mid = _CODEX_IDS.get(seconds)
        used = _pct(w.get("used_percent"))
        if mid is None:
            dropped.append(f"{key}: window length is not 604800 s or 18000 s")
            continue
        if used is None:
            dropped.append(f"{mid}: used_percent unreadable")
            continue
        if mid in seen:
            dropped.append(f"{key}: a second {seconds} s window; the first is kept")
            continue
        seen.add(mid)
        meters.append(_meter(mid, used, seconds // 60, _unix_reset(w.get("reset_at"))))

    if not meters:
        raise ScrapeError(SHAPE_CHANGED, "Codex usage JSON has no window of a known length "
                                         "(604800 s or 18000 s) with a readable percent")
    return _finish(source, observed, meters, "Codex usage JSON", dropped)


PARSERS = {"claude": claude_observation, "codex": codex_observation}


# ---------------------------------------------------------------- delivery

def parse_target(value):
    """`stdout`, `cmd` or `unix:PATH` -> (kind, path or None). For argparse `type=`."""
    if value in ("stdout", "cmd"):
        return value, None
    if value.startswith("unix:") and len(value) > len("unix:"):
        return "unix", value[len("unix:"):]
    raise argparse.ArgumentTypeError(f"--deliver must be stdout, cmd or unix:PATH, not {value!r}")


OBSERVE_ARGV = ("token-usage", "observe")


def _run(argv, data):
    try:
        p = subprocess.run(list(argv), input=data, capture_output=True, timeout=60)
    except FileNotFoundError:
        raise ScrapeError(DELIVERY_FAILED, f"{argv[0]} not found on PATH")
    except subprocess.TimeoutExpired:
        raise ScrapeError(DELIVERY_FAILED, f"{' '.join(argv)} timed out")
    return p.returncode, p.stdout, p.stderr


# What the service did with an observation (spec: "How the scraper learns the outcome").
PRINTED = "printed"    # --deliver stdout: nothing was stored
STORED = "stored"      # at least one meter accepted
IGNORED = "ignored"    # every meter already had a reading at least as new: success
REJECTED = "rejected"  # permanent: do not retry the same document
BUSY = "busy"          # the store was locked: retry later


class Delivery:
    """The outcome of deliver(): one of the constants above, the ids, and the service's reason."""

    def __init__(self, outcome, accepted=(), ignored=(), reason=None):
        self.outcome, self.accepted, self.ignored, self.reason = outcome, list(accepted), list(ignored), reason

    def __repr__(self):
        return f"Delivery({self.outcome!r}, accepted={self.accepted}, ignored={self.ignored}, reason={self.reason!r})"


def _one_line(raw, limit=200):
    text = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else (raw or "")
    return " ".join(text.split())[:limit]


def _accepted(raw, where):
    """The service's success reply {"accepted": [ids], "ignored": [ids]} as a Delivery."""
    try:
        reply = json.loads(raw)
    except ValueError:
        reply = None
    ok = isinstance(reply, dict) and all(
        isinstance(reply.get(k), list) and all(isinstance(i, str) for i in reply[k])
        for k in ("accepted", "ignored"))
    if not ok:
        raise ScrapeError(DELIVERY_FAILED, f"{where}: success without an accepted/ignored reply")
    return Delivery(STORED if reply["accepted"] else IGNORED, reply["accepted"], reply["ignored"])


# token-usage reports a held store lock as "token-usage: another scan holds the lock".
_LOCK_MESSAGE = re.compile(r"\block\b", re.IGNORECASE)


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path, timeout):
        super().__init__("localhost", timeout=timeout)
        self._path = path

    def connect(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        try:
            s.connect(self._path)
        except OSError:
            s.close()
            raise
        self.sock = s


def _post_unix(path, data, timeout=30):
    conn = _UnixHTTPConnection(path, timeout)
    try:
        conn.request("POST", "/v1/observations", body=data,
                     headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        text = resp.read(65536)
    except (OSError, http.client.HTTPException) as e:
        raise ScrapeError(DELIVERY_FAILED, f"cannot POST to {path}: {e}")
    finally:
        conn.close()
    if resp.status == 200:
        return _accepted(text, f"POST {path}")
    try:
        reason = json.loads(text).get("error")
    except (ValueError, AttributeError):
        reason = None
    reason = _one_line(reason if isinstance(reason, str) else text) or f"HTTP {resp.status}"
    if resp.status in (400, 413):
        return Delivery(REJECTED, reason=reason)
    if resp.status == 503:
        return Delivery(BUSY, reason=reason)
    raise ScrapeError(DELIVERY_FAILED, f"service answered {resp.status}: {reason}")


def serialize(observation):
    return json.dumps(observation, indent=1) + "\n"


def deliver(observation, target, runner=None, out=None):
    """Hand one observation to `target` ("stdout", "cmd", "unix:PATH", or a parse_target pair).

    Returns a Delivery whose outcome is PRINTED, STORED, IGNORED, REJECTED or BUSY.
    Raises ScrapeError(DELIVERY_FAILED) when the service cannot be reached or its
    answer is outside the spec. runner(argv, data_bytes) -> (returncode, stdout_bytes,
    stderr_bytes) replaces the subprocess for "cmd"; out replaces sys.stdout.

    cmd: exit 0 with {"accepted", "ignored"} on stdout is STORED or IGNORED; exit 1
    is BUSY when stderr names the store lock, else REJECTED with stderr as the
    reason; any other exit is DELIVERY_FAILED. unix: 200 as for exit 0; 400 and
    413 REJECTED; 503 BUSY; anything else DELIVERY_FAILED.
    """
    kind, path = parse_target(target) if isinstance(target, str) else target
    text = serialize(observation)
    if kind == "stdout":
        (out or sys.stdout).write(text)
        return Delivery(PRINTED)
    if kind == "cmd":
        code, stdout, err = (runner or _run)(OBSERVE_ARGV, text.encode())
        where = " ".join(OBSERVE_ARGV)
        if code == 0:
            return _accepted(stdout, where)
        reason = _one_line(err) or f"exit {code}"
        if code == 1:
            return Delivery(BUSY if _LOCK_MESSAGE.search(reason) else REJECTED, reason=reason)
        raise ScrapeError(DELIVERY_FAILED, f"{where} exited {code}: {reason}")
    if kind == "unix":
        return _post_unix(path, text.encode())
    raise ValueError(f"unknown target {kind!r}")


# ---------------------------------------------------------------- fetch: pure parts

class Fetcher:
    """Interface. fetch(service) -> (decoded usage JSON, aware datetime it was seen)."""

    def login(self, service):
        raise NotImplementedError

    def fetch(self, service):
        raise NotImplementedError


# Where each fetch goes and which of the page's own requests it keeps. The
# patterns are the Android scrapers' (ClaudeScraper/CodexScraper CAPTURE_SCRIPT).
SITES = {
    "claude": {"usage_url": "https://claude.ai/settings/usage", "origin": "https://claude.ai",
               "pattern": r"^/api/organizations/[^/]+/usage$"},
    "codex": {"usage_url": "https://chatgpt.com/settings/usage", "origin": "https://chatgpt.com",
              "pattern": r"^/backend-api/wham/usage$"},
}
HANDLER = "quotawatch"
FETCH_TIMEOUT_S = 45.0  # UsageScraper.TIMEOUT_MS
GRACE_S = 1.0           # after the first usage response, wait this long for a newer one
LOGIN_SETTLE_S = 3.0    # a login URL must hold this long (a redirect may pass through one)
MAX_BODY_CHARS = 1 << 20

_LOGIN_SEGMENTS = ("login", "log-in", "signin", "sign-in", "auth", "oauth")


def capture_path_matches(service, path):
    """Python twin of the hook's pathname test (the same regex source)."""
    return re.search(SITES[service]["pattern"], path) is not None


def is_login_url(service, url):
    """True when `url` is a sign-in page or anywhere off the service's origin."""
    if not url or url == "about:blank":
        return False
    u = urlsplit(url)
    origin = urlsplit(SITES[service]["origin"])
    if (u.scheme, u.hostname, u.port) != (origin.scheme, origin.hostname, origin.port):
        return True
    return any(seg.lower().startswith(_LOGIN_SEGMENTS) for seg in u.path.split("/") if seg)


def has_display(env=None):
    env = os.environ if env is None else env
    return bool(env.get("DISPLAY") or env.get("WAYLAND_DISPLAY"))


def profile_dir(service, env=None):
    """$XDG_DATA_HOME/quotawatch/webkit/<service> (default ~/.local/share)."""
    if service not in SERVICES:
        raise ValueError(f"unknown service {service!r}")
    env = os.environ if env is None else env
    base = env.get("XDG_DATA_HOME") or ""
    if not os.path.isabs(base):  # the XDG spec says to ignore a relative value
        base = os.path.join(env.get("HOME") or os.path.expanduser("~"), ".local", "share")
    return os.path.join(base, "quotawatch", "webkit", service)


def ensure_private_dir(path):
    """Create path (and quotawatch/webkit above it) as 0700 dirs owned by us; refuse otherwise."""
    webkit = os.path.dirname(path)
    for d in (os.path.dirname(webkit), webkit, path):
        os.makedirs(d, mode=0o700, exist_ok=True)
        st = os.lstat(d)
        if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid():
            raise ScrapeError(FETCH_FAILED, f"{d} is not a directory owned by this user")
        if stat.S_IMODE(st.st_mode) != 0o700:
            os.chmod(d, 0o700)
    return path


_HOOK = r"""
(function() {
  if (window.__qwHooked) return;
  Object.defineProperty(window, '__qwHooked', {value: true});
  var H = window.webkit && window.webkit.messageHandlers && window.webkit.messageHandlers[%(handler)s];
  if (!H) return;
  var RE = new RegExp(%(pattern)s);
  var seq = 0, paths = {};
  function post(m) { try { H.postMessage(JSON.stringify(m)); } catch (e) {} }
  // The pathname of a same-origin URL that matches, else null.
  function match(u) {
    try {
      var p = new URL(u, window.location.href);
      if (p.origin !== window.location.origin) return null;
      return RE.test(p.pathname) ? p.pathname : null;
    } catch (e) { return null; }
  }
  // Every distinct matching path is noted when a request starts and again for its
  // final URL; a second one makes the capture ambiguous (whose usage is shown?).
  function note(path) {
    paths[path] = true;
    if (Object.keys(paths).length > 1) { post({ambiguous: true}); return false; }
    return true;
  }
  function done(n, finalUrl, status, text) {
    var p = finalUrl ? match(finalUrl) : null;  // a redirect elsewhere is dropped
    if (!p || !note(p)) return;
    var ok = status >= 200 && status < 300;
    post({n: n, status: status, body: ok && typeof text === 'string' ? text : null});
  }
  var origFetch = window.fetch;
  if (typeof origFetch === 'function') {
    window.fetch = function(input) {
      var pr = origFetch.apply(this, arguments);
      try {
        var u = typeof input === 'string' ? input : (input && input.url) || String(input);
        var p = match(u);
        if (p && note(p)) {
          var n = ++seq;
          pr.then(function(r) {
            try {
              if (r) r.clone().text().then(function(t) { done(n, r.url, r.status, t); }, function() {});
            } catch (e) {}
          }, function() {});
        }
      } catch (e) {}
      return pr;
    };
  }
  var X = window.XMLHttpRequest && window.XMLHttpRequest.prototype;
  if (X) {
    var origOpen = X.open, origSend = X.send;
    X.open = function(method, u) {
      try { this.__qwPath = match(String(u)); } catch (e) {}
      return origOpen.apply(this, arguments);
    };
    X.send = function() {
      var x = this;
      try {
        if (x.__qwPath && note(x.__qwPath)) {
          var n = ++seq;
          x.addEventListener('load', function() {
            try {
              var t = null;
              if (x.responseType === '' || x.responseType === 'text') t = x.responseText;
              else if (x.responseType === 'json') t = JSON.stringify(x.response);
              done(n, x.responseURL, x.status, t);
            } catch (e) {}
          });
        }
      } catch (e) {}
      return origSend.apply(this, arguments);
    };
  }
})();
"""


def hook_script(service):
    """Document-start script for the fetch page, after ResponseCapture.kt.

    It wraps the page's fetch and XMLHttpRequest. When the PAGE requests a
    same-origin path matching SITES[service]["pattern"], the response's status
    and text are posted to the `quotawatch` script message handler as
    {"n", "status", "body"} (body null unless 2xx), or {"ambiguous": true} once
    two distinct matching paths have been seen. It makes no request of its own,
    reads no header or cookie, and always hands the page its original promise.
    """
    return _HOOK % {"handler": json.dumps(HANDLER),
                    "pattern": json.dumps(SITES[service]["pattern"])}


class FetchMonitor:
    """The fetch's decisions, fed by the WebKit callbacks and a clock (seconds, monotonic).

    poll(now) returns None (keep waiting) or (body_text, observed_at), or raises
    ScrapeError. Order: load failure; ambiguity; a 2xx usage body once GRACE_S has
    passed since the first (newest request wins); a 401/403 with no body after
    GRACE_S; a login URL held LOGIN_SETTLE_S; the deadline.
    """

    def __init__(self, service, start, timeout=FETCH_TIMEOUT_S, wall=None):
        self.service, self.start, self.timeout = service, start, timeout
        self._wall = wall or (lambda: datetime.now(timezone.utc))
        self.best = None        # (n, body_text, observed_at)
        self.first_at = None
        self.denied_at = None
        self.ambiguous = False
        self.failed = None
        self.login_since = None
        self.uri = None

    def on_uri(self, uri, now):
        self.uri = uri
        if is_login_url(self.service, uri):
            if self.login_since is None:
                self.login_since = now
        else:
            self.login_since = None

    def on_load_failed(self, message):
        if self.failed is None:
            self.failed = str(message)[:200]

    def on_message(self, text, now):
        """One message from the hook. Malformed ones are ignored (the page could post anything)."""
        if not isinstance(text, str) or len(text) > MAX_BODY_CHARS + 4096:
            return
        try:
            m = json.loads(text)
        except ValueError:
            return
        if not isinstance(m, dict):
            return
        if m.get("ambiguous") is True:
            self.ambiguous = True
            return
        n, status, body = m.get("n"), m.get("status"), m.get("body")
        if not contract._int(n) or not contract._int(status):
            return
        if status in (401, 403):
            if self.denied_at is None:
                self.denied_at = now
            return
        if not 200 <= status < 300 or not isinstance(body, str) or len(body) > MAX_BODY_CHARS:
            return
        if self.best is None or n > self.best[0]:
            self.best = (n, body, self._wall())
        if self.first_at is None:
            self.first_at = now

    def poll(self, now):
        if self.failed is not None:
            raise ScrapeError(FETCH_FAILED, f"the usage page failed to load: {self.failed}")
        if self.ambiguous:
            raise ScrapeError(AMBIGUOUS, "the page loaded usage from two different paths "
                                         "(two organizations?); not guessing which is shown")
        if self.best is not None and now - self.first_at >= GRACE_S:
            return self.best[1], self.best[2]
        if self.best is None and self.denied_at is not None and now - self.denied_at >= GRACE_S:
            raise ScrapeError(LOGGED_OUT, f"the usage request was refused; run "
                                          f"`scrape login {self.service}`")
        if self.login_since is not None and now - self.login_since >= LOGIN_SETTLE_S:
            raise ScrapeError(LOGGED_OUT, f"redirected to a sign-in page; run "
                                          f"`scrape login {self.service}`")
        if now - self.start >= self.timeout:
            if self.best is not None:
                return self.best[1], self.best[2]
            if self.login_since is not None:
                raise ScrapeError(LOGGED_OUT, f"on a sign-in page at the deadline; run "
                                              f"`scrape login {self.service}`")
            raise ScrapeError(TIMEOUT, f"no usage response within {self.timeout:.0f} s")
        return None


def decode_body(text):
    """The captured body text as JSON; a non-JSON body is NOT_USAGE."""
    try:
        return json.loads(text)
    except ValueError:
        raise ScrapeError(NOT_USAGE, "the usage response was not JSON")


# ---------------------------------------------------------------- command line

def _default_fetcher():
    from .scrape_webkit import WebKitFetcher
    return WebKitFetcher()


def _out(args):
    # cli.py sets args.out (a text stream). Its args.runner is (argv, timeout) and
    # cannot carry the document on stdin, so `cmd` delivery keeps its own runner.
    return getattr(args, "out", None) or sys.stdout


# `scrape run` / `scrape parse` exit codes. 4 (ignored) is a success: a timer unit
# should list it in SuccessExitStatus=.
EXIT = {PRINTED: 0, STORED: 0, IGNORED: 4, REJECTED: 5, BUSY: 6}
EXIT_FAILED, EXIT_USAGE, EXIT_LOGGED_OUT, EXIT_DELIVERY = 1, 2, 3, 7


def _fail(e):
    print(f"quotawatch scrape: {e.reason}: {e.message}", file=sys.stderr)
    return {LOGGED_OUT: EXIT_LOGGED_OUT, DELIVERY_FAILED: EXIT_DELIVERY}.get(e.reason, EXIT_FAILED)


def _report(dropped, result):
    for d in dropped:
        print(f"quotawatch scrape: dropped {d}", file=sys.stderr)
    if result.outcome in (REJECTED, BUSY):
        print(f"quotawatch scrape: {result.outcome}: {result.reason}", file=sys.stderr)
    elif result.outcome == IGNORED:
        print("quotawatch scrape: ignored: the service already has readings at least as new",
              file=sys.stderr)
    return EXIT[result.outcome]


def _cmd_parse(args):
    try:
        if args.file in (None, "-"):
            stdin = getattr(args, "stdin", None)  # cli.py: a binary stream, or None
            raw = stdin.read().decode("utf-8") if stdin is not None else sys.stdin.read()
        else:
            with open(args.file, encoding="utf-8") as f:
                raw = f.read()
        observed = args.observed_at or datetime.now(timezone.utc)
        dropped = []
        obs = PARSERS[args.service](decode_body(raw), observed, dropped=dropped)
        return _report(dropped, deliver(obs, "stdout", out=_out(args)))
    except ScrapeError as e:
        return _fail(e)
    except (OSError, ValueError) as e:
        print(f"quotawatch scrape: {e}", file=sys.stderr)
        return EXIT_USAGE


def _cmd_login(args):
    try:
        _default_fetcher().login(args.service)
    except ScrapeError as e:
        return _fail(e)
    return 0


def _cmd_run(args):
    try:
        body, observed = _default_fetcher().fetch(args.service)
        dropped = []
        obs = PARSERS[args.service](body, observed, dropped=dropped)
        return _report(dropped, deliver(obs, args.deliver, out=_out(args)))
    except ScrapeError as e:
        return _fail(e)


def _time_arg(value):
    if contract.parse_time(value) is None:
        raise argparse.ArgumentTypeError("expected an ISO-8601 UTC time like 2026-11-12T15:00:00Z")
    return value


def _add_commands(parser):
    parser.set_defaults(func=lambda args: (parser.print_help(sys.stderr), 2)[1])
    sub = parser.add_subparsers(dest="scrape_command", metavar="{parse,login,run}")
    p = sub.add_parser("parse", help="turn a recorded usage JSON body into an observation (no display)")
    p.add_argument("service", choices=SERVICES)
    p.add_argument("file", nargs="?", help="the body; stdin when absent or -")
    p.add_argument("--observed-at", type=_time_arg, metavar="TIME",
                   help="when the body was seen (default now); a recorded body needs its own time")
    p.set_defaults(func=_cmd_parse)
    p = sub.add_parser("login", help="open a window on the usage page to sign in; close it when done")
    p.add_argument("service", choices=SERVICES)
    p.set_defaults(func=_cmd_login)
    p = sub.add_parser("run", help="fetch the usage page off-screen and deliver one observation")
    p.add_argument("service", choices=SERVICES)
    p.add_argument("--deliver", type=parse_target, default=("stdout", None),
                   metavar="stdout|cmd|unix:PATH", help="where the observation goes (default stdout)")
    p.set_defaults(func=_cmd_run)
    return parser


def register(subparsers):
    """Add `scrape {parse,login,run}` to a parent CLI. Each leaf sets func(args) -> exit code."""
    return _add_commands(subparsers.add_parser(
        "scrape", help="read a logged-in usage page and hand the quota service an observation"))


def main(argv=None):
    parser = _add_commands(argparse.ArgumentParser(prog="python3 -m quotawatch.scrape"))
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())

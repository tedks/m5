"""Drive the M5StickC QuotaWatch display from a quota-snapshot/1 over BLE.

This is the spec's "BLE lines" view (docs/specs/quota-service.md) encoded for
the existing, fixed wire contract that the Android phone already speaks:
newline-separated ``Name:used:limit:unit`` rows written to one GATT
characteristic. Standard library only at import time; the optional ``bleak``
package is imported inside ``send`` and nowhere else.

What the firmware (firmware/src/main.cpp) accepts, and therefore what this
module enforces before anything reaches the wire:

* ``parseQuotaData`` copies at most 511 bytes into a 512-byte buffer and
  silently truncates the rest, so ``payload`` refuses anything longer.
* Lines are split on ``\\n`` with ``strtok_r`` (empty lines are skipped, so a
  trailing newline would be harmless; the phone sends none and neither do we).
* Each line is parsed with ``sscanf("%15[^:]:%f:%f:%7s")``: the name is 1-15
  bytes containing no ``:``; a longer name makes the row fail to parse and the
  firmware drops it without a trace. The two numbers are C floats (the phone
  sends Kotlin Float text such as ``22.0``; integers parse the same way). The
  unit is 1-7 non-whitespace bytes.
* At most MAX_QUOTAS = 12 rows are kept; later ones are dropped. Rows render
  six to a page (PAGE_SIZE), so the spec's six-line limit is exactly one page;
  up to 12 is allowed here (two pages), never more.
* Names are drawn with the TFT's built-in fonts, which cover printable ASCII;
  anything else is replaced here rather than sent.
"""
import argparse
import json
import math
import re
import sys
import time
from datetime import datetime, timezone

from . import contract

SERVICE_UUID = "a1b2c3d4-e5f6-7890-abcd-ef1234567890"
QUOTA_CHAR_UUID = "a1b2c3d4-e5f6-7890-abcd-ef1234567891"

LINE_SEPARATOR = "\n"
FIELD_SEPARATOR = ":"
NAME_MAX = 15          # %15[^:] into char name[16]
UNIT_MAX = 7           # %7s into char unit[8]
MAX_QUOTAS = 12        # firmware MAX_QUOTAS
PAGE_SIZE = 6          # firmware PAGE_SIZE: rows per screen
DEFAULT_LIMIT = 6      # the spec's "at most six": one page
MAX_PAYLOAD = 511      # firmware buf[512] minus the NUL
PERCENT_LIMIT = 100
PERCENT_UNIT = "%"
REPLACEMENT = "?"

FIVE_HOUR_MINUTES = 300
WEEK_MINUTES = 10080

# One wire row as the firmware's sscanf would accept it, restricted to what a
# well-behaved writer sends: printable-ASCII name without ':', decimal numbers,
# printable-ASCII unit without whitespace.
_NUMBER = r"-?\d+(?:\.\d+)?"
WIRE_LINE = re.compile(
    rf"[\x20-\x39\x3b-\x7e]{{1,{NAME_MAX}}}:{_NUMBER}:{_NUMBER}:[\x21-\x7e]{{1,{UNIT_MAX}}}\Z")


class BleError(RuntimeError):
    """send could not deliver the payload (bleak missing, no device, write failed)."""


def wire_name(label, fallback):
    """label made safe for the firmware's name field.

    Every character outside printable ASCII, and every ':', becomes '?'; the
    result is cut to 15 characters. An empty result falls back to ``fallback``
    (a meter id, whose characters are already safe) treated the same way.
    """
    def clean(text):
        text = text if isinstance(text, str) else ""
        out = "".join(c if "\x20" <= c <= "\x7e" and c != FIELD_SEPARATOR else REPLACEMENT
                      for c in text)
        return out[:NAME_MAX]

    name = clean(label)
    if not name.strip():
        name = clean(fallback)
    if not name.strip():
        name = REPLACEMENT
    return name


def wire_percent(value):
    """used_percent as the integer sent on the wire: round half up, clamped to 0..100.

    Half up, not Python's round(): 42.5 shows as 43, so the display never
    under-reports by banker's rounding. 99.6 becomes 100, which the firmware
    renders as a full red bar reading "100%".
    """
    return max(0, min(PERCENT_LIMIT, math.floor(value + 0.5)))


def _usable_percent(value):
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value))


def _live(meter, now):
    """True when the meter has a reading that still applies at ``now``."""
    if meter.get("expired") is True:
        return False
    if not _usable_percent(meter.get("used_percent")):
        return False
    # Stale (more than contract.STALE_SECONDS old at send time) is shown as
    # unknown, which the watch cannot show, so the row is omitted. An
    # unparsable observed_at fails closed.
    observed = contract.parse_time(meter.get("observed_at"))
    if observed is None or contract.is_stale(observed, now):
        return False
    resets = meter.get("resets_at")
    if resets is None:
        return True
    reset_time = contract.parse_time(resets)
    # An unparsable reset time fails closed; a reset at or before now means
    # the reading is from a window that has ended, whatever the flag says.
    return reset_time is not None and reset_time > now


def _order(meter):
    window = meter.get("window_minutes")
    rank = {FIVE_HOUR_MINUTES: 0, WEEK_MINUTES: 1}.get(window, 2) \
        if isinstance(window, int) and not isinstance(window, bool) else 2
    return (rank, str(meter.get("id", "")))


def lines(snapshot, now, limit=DEFAULT_LIMIT):
    """Wire lines for the snapshot's meters, at most ``limit`` (0..12).

    One ``label:used:100:%`` line per meter that is live at ``now`` (an aware
    datetime): not flagged expired, with a numeric used_percent, observed no
    more than 6 hours before ``now`` (not ``contract.is_stale``), and whose
    resets_at, if any, is still in the future. Five-hour windows first, then
    weekly, then the rest, each group by id.
    """
    if not isinstance(now, datetime) or now.tzinfo is None:
        raise ValueError("now must be a timezone-aware datetime")
    if not isinstance(limit, int) or isinstance(limit, bool) or not 0 <= limit <= MAX_QUOTAS:
        raise ValueError(f"limit must be an integer in 0..{MAX_QUOTAS} "
                         f"(the firmware drops rows past {MAX_QUOTAS})")
    meters = [m for m in snapshot.get("meters", []) if isinstance(m, dict) and _live(m, now)]
    meters.sort(key=_order)
    out = []
    for m in meters[:limit]:
        name = wire_name(m.get("label"), m.get("id"))
        out.append(f"{name}:{wire_percent(m['used_percent'])}:{PERCENT_LIMIT}:{PERCENT_UNIT}")
    return out


def payload(wire_lines):
    """The bytes to write: lines joined by newline, no trailing newline (as the phone sends).

    Raises ValueError rather than letting the firmware truncate or drop
    anything: every line must match WIRE_LINE, there may be at most 12, and the
    encoded result must fit the firmware's 511-byte buffer. An empty list is
    valid and yields b"", which the firmware shows as its waiting screen.
    """
    wire_lines = list(wire_lines)
    if len(wire_lines) > MAX_QUOTAS:
        raise ValueError(f"{len(wire_lines)} lines; the firmware keeps at most {MAX_QUOTAS}")
    for i, line in enumerate(wire_lines):
        if not isinstance(line, str) or not WIRE_LINE.match(line):
            raise ValueError(f"line {i} is not a firmware-parsable row: {line!r}")
    data = LINE_SEPARATOR.join(wire_lines).encode("ascii")
    if len(data) > MAX_PAYLOAD:
        raise ValueError(f"payload is {len(data)} bytes; the firmware keeps at most {MAX_PAYLOAD}")
    return data


def send(data, address=None, timeout=20, *, connect=None):
    """Write a payload to the QuotaWatch characteristic. UNTESTED against hardware.

    ``data`` is the payload bytes, or a callable returning them, which is
    called once the connection is up, immediately before the write, so what
    is written reflects that instant rather than when the scan began.
    ``connect(address, timeout)`` returns an async context manager that
    scans (when ``address`` is None), connects, and yields an async
    ``write(bytes)``; the default uses the optional ``bleak`` library
    (imported here, not at module load). Tests inject their own.

    Without ``address`` the default scans for a device advertising
    SERVICE_UUID; the firmware stops advertising while any central is
    connected, so a phone that holds the connection makes the watch invisible
    here. It writes with response (the characteristic has only the WRITE
    property, and payloads longer than the ATT MTU need a long write, which
    is only defined for write-with-response), then disconnects. ``timeout``
    bounds the whole operation in seconds. Raises BleError on any failure.
    """
    def checked(body):
        if not isinstance(body, (bytes, bytearray)) or len(body) > MAX_PAYLOAD:
            raise ValueError(f"data must be bytes of at most {MAX_PAYLOAD}; build it with payload()")
        return bytes(body)

    if not callable(data):
        data = checked(data)  # refused before bleak is imported
    session = (connect or _bleak_connect)(address, timeout)
    import asyncio

    async def run():
        async with session as write:
            await write(checked(data() if callable(data) else data))

    try:
        asyncio.run(asyncio.wait_for(run(), timeout))
    except BleError:
        raise
    except asyncio.TimeoutError as e:
        raise BleError(f"timed out after {timeout}s") from e
    except Exception as e:  # bleak and BlueZ raise a variety of types
        raise BleError(f"BLE write failed: {e}") from e


def _bleak_connect(address, timeout):
    """The real scan / connect / write, through bleak."""
    try:
        from bleak import BleakClient, BleakScanner
    except ImportError as e:
        raise BleError("the 'bleak' package is required for 'ble send' "
                       "(pip install bleak); see desktop/BLE.md") from e
    import contextlib

    @contextlib.asynccontextmanager
    async def session():
        target = address
        if target is None:
            def advertises(_device, adv):
                return SERVICE_UUID in [u.lower() for u in (adv.service_uuids or [])]
            target = await BleakScanner.find_device_by_filter(advertises, timeout=timeout)
            if target is None:
                raise BleError("no QuotaWatch device advertising; is another central "
                               "(the phone) connected to it?")
        async with BleakClient(target, timeout=timeout) as client:
            async def write(body):
                await client.write_gatt_char(QUOTA_CHAR_UUID, body, response=True)
            yield write

    return session()


# --- command line -----------------------------------------------------------

def _now():
    return datetime.now(timezone.utc)


def _load_view(args, timeout=20):
    """Load every source through quotawatch.source and merge them. A failed
    source is reported on stderr; the view holds the rest. Every source
    failing is an error (exit 1)."""
    from . import merge, source
    specs = list(args.source or [])
    if getattr(args, "source_pos", None) is not None:
        specs.insert(0, args.source_pos)
    # Sources load concurrently under one deadline `timeout` seconds away.
    snaps, errors = source.load_all(specs or source.default_specs(), timeout,
                                    runner=getattr(args, "runner", None),
                                    stdin=getattr(args, "stdin", None) or sys.stdin)
    for spec, reason in errors:
        print(f"quotawatch ble: {spec}: {reason}", file=sys.stderr)
    if not snaps:
        raise ValueError("no source could be read")
    return merge.merge(snaps, errors, getattr(args, "now", None) or _now())


def _lines_now(args, view):
    """Wire lines for `view` as of the clock read here (or --now): the merge is
    decided again at that instant, so nothing expired or stale meanwhile is sent."""
    from . import merge
    now = getattr(args, "now", None) or _now()
    return lines({"meters": merge.reage(view, now)["meters"]}, now, limit=args.limit)


def _out(args):
    """cli.py passes its output stream as args.out; standalone, stdout."""
    return getattr(args, "out", None) or sys.stdout


def _reporting(handler):
    """Turn the expected failures into a message and exit code 1."""
    def run(args):
        try:
            return handler(args)
        except (OSError, ValueError, BleError) as e:
            print(f"quotawatch ble: {e}", file=sys.stderr)
            return 1
    return run


@_reporting
def _cmd_lines(args):
    out = _out(args)
    for line in _lines_now(args, _load_view(args)):
        out.write(line + "\n")
    return 0


MIN_WRITE_SECONDS = 5  # of --timeout, reserved for the scan, connect and write
MIN_LOAD_SECONDS = 1   # of --timeout, the least left for loading the sources
WAKE_SLACK_SECONDS = 0.1  # load_all's wait wakes a few ms after deadline + grace
_monotonic = time.monotonic  # tests replace it with a fake clock


def _min_timeout():
    from .source import GRACE_SECONDS  # load_all may wait this long past its deadline
    return MIN_WRITE_SECONDS + MIN_LOAD_SECONDS + GRACE_SECONDS + WAKE_SLACK_SECONDS


@_reporting
def _cmd_send(args):
    # --timeout bounds the whole command. The write's reserve, and the grace
    # load_all may take past its own deadline, are set aside first; the sources
    # load in what remains, so a slow source is dropped (and reported) and the
    # write still gets at least MIN_WRITE_SECONDS, or nothing is started.
    from .source import GRACE_SECONDS
    if args.timeout < _min_timeout():
        print(f"quotawatch ble: --timeout must be at least {_min_timeout():g}s "
              f"({MIN_WRITE_SECONDS}s are reserved for the write)", file=sys.stderr)
        return 2
    deadline = _monotonic() + args.timeout
    view = _load_view(args, timeout=args.timeout - MIN_WRITE_SECONDS - GRACE_SECONDS - WAKE_SLACK_SECONDS)
    remaining = deadline - _monotonic()
    if remaining < MIN_WRITE_SECONDS:  # loading overran its share: do not start a scan
        raise BleError(f"loading the sources overran its share of --timeout {args.timeout:g}s: "
                       f"{max(0, remaining):.1f}s left, the write needs {MIN_WRITE_SECONDS}s; nothing sent")
    sent = []

    def build():  # called by send() with the connection up, just before the write
        wire = _lines_now(args, view)
        sent.append(len(wire))
        return payload(wire)

    send(build, address=args.address, timeout=remaining)
    print(f"sent {sent[0]} line(s)", file=sys.stderr)
    return 0


def _add_common(p):
    p.add_argument("--source", action="append", metavar="SPEC",
                   help="file:PATH or PATH, '-' (stdin), local, ssh:HOST[?no-scan], unix:PATH; "
                        "repeatable, merged (default: $QUOTAWATCH_SOURCES, else local)")
    p.add_argument("--limit", type=int, default=DEFAULT_LIMIT,
                   help=f"at most this many rows, 0..{MAX_QUOTAS} (default {DEFAULT_LIMIT}: one page)")
    p.add_argument("--now", type=_time_arg, help=argparse.SUPPRESS)  # fixes the clock for tests


def _time_arg(value):
    t = contract.parse_time(value)
    if t is None:
        raise argparse.ArgumentTypeError("expected YYYY-MM-DDTHH:MM:SSZ")
    return t


def register(subparsers):
    """Add ``ble lines`` and ``ble send``. Each leaf sets ``func(args) -> exit code``."""
    ble = subparsers.add_parser("ble", help="M5 QuotaWatch over BLE")
    sub = ble.add_subparsers(dest="ble_command", required=True)
    p = sub.add_parser("lines", help="print the wire lines for a snapshot")
    _add_common(p)
    p.add_argument("source_pos", nargs="?", metavar="SOURCE",
                   help="same as --source")
    p.set_defaults(func=_cmd_lines)
    p = sub.add_parser("send", help="write the lines to the watch (needs bleak; untested)")
    _add_common(p)
    p.add_argument("source_pos", nargs="?", metavar="SOURCE", help="same as --source")
    p.add_argument("--address", help="device address; default: scan for the service UUID")
    p.add_argument("--timeout", type=float, default=20, help="seconds for the whole command: loading the sources and the BLE write (default 20)")
    p.set_defaults(func=_cmd_send)
    return ble


def main(argv=None):
    parser = argparse.ArgumentParser(prog="quotawatch.ble")
    sub = parser.add_subparsers(dest="command", required=True)
    # Standalone form: 'lines'/'send' at the top level, same as 'quotawatch ble ...'.
    register(sub)
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] != "ble" and argv[0] not in ("-h", "--help"):
        argv = ["ble"] + argv
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())

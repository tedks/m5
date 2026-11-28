"""python3 -m quotawatch {snapshot,bar,board} [--source SPEC]...

Sources come from repeatable --source, else $QUOTAWATCH_SOURCES (comma
separated), else `local`; they are fetched concurrently (see source.py for
spec syntax). `--now TIME` (hidden) fixes the clock for tests.

Exit codes: snapshot and board exit 1 when every source failed (after
printing what they have); bar exits 0 then too, so a timer that runs it does
not flap, and `bar --write` always leaves a line in the file, ending in the
local time it was written.

Optional sibling modules (quotawatch.scrape, quotawatch.ble) add subcommands
through `register(subparsers)`. A registered subparser must
`set_defaults(func=f)` where f(args) returns an exit code (None means 0). A
module that is absent, or whose import raises ImportError (e.g. a missing
optional dependency), is skipped silently; any other exception propagates.
"""
import argparse
import importlib
import json
import os
import shutil
import sys
import time

from . import bar, board, merge, source
from .contract import parse_time

OPTIONAL = ("scrape", "ble")
def _time(value):
    t = parse_time(value)
    if t is None:
        raise argparse.ArgumentTypeError("expected YYYY-MM-DDTHH:MM:SSZ")
    return t


def _positive(value):
    v = float(value)
    if not v > 0:
        raise argparse.ArgumentTypeError("must be > 0")
    return v


def _count(value):
    try:
        v = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("expected a whole number") from None
    if v < 0:
        raise argparse.ArgumentTypeError("must be >= 0")
    return v


def build_parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--source", action="append", metavar="SPEC",
                        help="file:PATH, -, local, ssh:HOST[?no-scan], unix:PATH (repeatable)")
    common.add_argument("--timeout", type=_positive, default=20, metavar="SECONDS",
                        help="per-source timeout (default 20)")
    common.add_argument("--now", type=_time, help=argparse.SUPPRESS)

    parser = argparse.ArgumentParser(prog="quotawatch", description="Frontends of the quota service.")
    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    p = sub.add_parser("snapshot", parents=[common], help="print the merged view as JSON")
    p.set_defaults(func=cmd_snapshot)
    p = sub.add_parser("bar", parents=[common], help="the i3status segment")
    p.add_argument("--write", nargs="?", const="", metavar="PATH",
                   help="write it atomically (default $XDG_RUNTIME_DIR/quotawatch/i3status)")
    p.add_argument("--no-clock", action="store_true",
                   help="omit the trailing weekday and HH:MM (local time the line was written)")
    p.set_defaults(func=cmd_bar)
    p = sub.add_parser("board", parents=[common], help="the terminal budget view")
    p.add_argument("--watch", type=_positive, metavar="SECONDS", help="redraw every SECONDS")
    p.add_argument("--seats", type=_count, default=3, metavar="N",
                   help="seats per project, and sub-agents per seat (default 3; 0 = all)")
    p.add_argument("--projects", type=_count, default=12, metavar="N",
                   help="project rows (default 12; 0 = all)")
    p.add_argument("--project", action="append", metavar="NAME",
                   help="only this project, with all its seats (repeatable)")
    p.set_defaults(func=cmd_board)

    for name in OPTIONAL:
        try:
            module = importlib.import_module("quotawatch." + name)
        except ImportError:
            continue
        register = getattr(module, "register", None)
        if callable(register):
            register(sub)
    return parser


def specs(args):
    return args.source or source.default_specs()


def gather(args):
    """(view, now, any_source_ok). The render clock is read after the sources
    have loaded, so a reading that expired or went stale while a slow source
    loaded is shown as such, and the bar's time is when the line was made.
    --now pins it for tests."""
    snaps, errors = source.load_all(specs(args), args.timeout, runner=args.runner, stdin=args.stdin)
    now = args.now or merge.utcnow()
    return merge.merge(snaps, errors, now), now, bool(snaps)


def cmd_snapshot(args):
    view, _, ok = gather(args)
    shown = {k: v for k, v in view.items() if not k.startswith("_")}  # not the raw inputs again
    args.out.write(json.dumps(shown, indent=1) + "\n")
    return 0 if ok else 1


def cmd_bar(args):
    path = args.write
    if path == "":
        runtime = os.environ.get("XDG_RUNTIME_DIR")
        if not runtime:
            print("quotawatch: XDG_RUNTIME_DIR is not set; pass --write PATH", file=sys.stderr)
            return 2
        path = os.path.join(runtime, "quotawatch", "i3status")
    clock = not args.no_clock
    try:
        view, now, _ = gather(args)
        line = bar.segment(view, now, clock=clock, tz=args.tz)
    except BaseException:
        if path is not None:  # a bug must not leave an old, confident line behind
            bar.write_segment(path, bar.fallback(args.now or merge.utcnow(), clock, args.tz))
        raise
    if path is None:
        args.out.write(line + "\n")
    else:
        bar.write_segment(path, line)
    return 0


def cmd_board(args):
    while True:
        view, now, ok = gather(args)
        tty = args.out.isatty()
        width = shutil.get_terminal_size((120, 24)).columns if tty else 120
        text = board.render(view, now, width=width, color=tty and "NO_COLOR" not in os.environ,
                            seats=args.seats, projects=args.projects, only=args.project)
        if args.watch and tty:
            args.out.write("\x1b[H\x1b[2J")
        args.out.write(text + "\n")
        args.out.flush()
        if not args.watch:
            return 0 if ok else 1
        time.sleep(args.watch)  # Ctrl-C ends the watch: main() returns 130


def main(argv=None, *, runner=None, stdin=None, out=None, tz=None):
    """tz: the zone of the bar's clock (tests); None is the local zone."""
    args = build_parser().parse_args(argv)
    args.runner, args.stdin, args.out, args.tz = runner, stdin, out or sys.stdout, tz
    try:
        code = args.func(args)
    except KeyboardInterrupt:
        return 130
    except source.TooManySources as e:
        print(f"quotawatch: {e}", file=sys.stderr)
        return 2
    return 0 if code is None else code

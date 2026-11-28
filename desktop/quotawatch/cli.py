"""python3 -m quotawatch {snapshot,bar,board} [--source SPEC]...

Sources come from repeatable --source, else $QUOTAWATCH_SOURCES (comma
separated), else `local`; they are fetched concurrently (see source.py for
spec syntax). `--now TIME` (hidden) fixes the clock for tests.

Exit codes: snapshot and board exit 1 when every source failed (after
printing what they have); bar exits 0 then too, so a timer that runs it does
not flap, and `bar --write` always leaves a line in the file.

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
from concurrent.futures import ThreadPoolExecutor

from . import bar, board, merge, source
from .contract import parse_time

OPTIONAL = ("scrape", "ble")
FALLBACK_LINE = "quota ? ~"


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
    p.set_defaults(func=cmd_bar)
    p = sub.add_parser("board", parents=[common], help="the terminal budget view")
    p.add_argument("--watch", type=_positive, metavar="SECONDS", help="redraw every SECONDS")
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
    if args.source:
        return args.source
    env = [s.strip() for s in os.environ.get("QUOTAWATCH_SOURCES", "").split(",")]
    return [s for s in env if s] or ["local"]


def gather(args):
    """(view, any_source_ok) for the sources and clock in args."""
    now = args.now or merge.utcnow()
    todo = specs(args)
    with ThreadPoolExecutor(max_workers=len(todo)) as pool:
        futures = [pool.submit(source.load, spec, args.timeout, runner=args.runner, stdin=args.stdin)
                   for spec in todo]
    snaps, errors = [], []
    for fut in futures:
        try:
            snaps.append(fut.result())
        except source.SourceError as e:
            errors.append((e.spec, e.reason))
    return merge.merge(snaps, errors, now), now, bool(snaps)


def cmd_snapshot(args):
    view, _, ok = gather(args)
    args.out.write(json.dumps(view, indent=1) + "\n")
    return 0 if ok else 1


def cmd_bar(args):
    path = args.write
    if path == "":
        runtime = os.environ.get("XDG_RUNTIME_DIR")
        if not runtime:
            print("quotawatch: XDG_RUNTIME_DIR is not set; pass --write PATH", file=sys.stderr)
            return 2
        path = os.path.join(runtime, "quotawatch", "i3status")
    try:
        view, now, _ = gather(args)
        line = bar.segment(view, now)
    except BaseException:
        if path is not None:  # a bug must not leave an old, confident line behind
            bar.write_segment(path, FALLBACK_LINE)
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
        text = board.render(view, now, width=width, color=tty and "NO_COLOR" not in os.environ)
        if args.watch and tty:
            args.out.write("\x1b[H\x1b[2J")
        args.out.write(text + "\n")
        args.out.flush()
        if not args.watch:
            return 0 if ok else 1
        time.sleep(args.watch)  # Ctrl-C ends the watch: main() returns 130


def main(argv=None, *, runner=None, stdin=None, out=None):
    args = build_parser().parse_args(argv)
    args.runner, args.stdin, args.out = runner, stdin, out or sys.stdout
    try:
        code = args.func(args)
    except KeyboardInterrupt:
        return 130
    return 0 if code is None else code

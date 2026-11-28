"""Obtain quota-snapshot/1 documents from a local or remote quota service.

A source spec is one of:

  file:PATH or PATH   read a file (a bare string that is not another kind is a path)
  -                   read standard input
  local               run `token-usage snapshot --panes` here
  ssh:HOST            run the same over `ssh -o BatchMode=yes -o ConnectTimeout=N`
  ssh:HOST?no-scan    ... with `--no-scan` (read the store, do not rescan transcripts)
  unix:PATH           HTTP GET /v1/snapshot from `token-usage serve --socket PATH`

Assumptions: `token-usage` is on PATH (here, or in the remote login shell for
ssh); ssh authenticates by key without prompting (BatchMode makes a prompt a
failure, not a hang). HOST must look like a hostname or ssh config alias
(letters, digits, dots, hyphens, not starting with a hyphen); a `user@` prefix
is not accepted, put the user in ~/.ssh/config. HOST is a single argv element
after `--`, never interpreted by a local shell.

Bounds. `timeout` bounds a command's whole run (the child is killed) and,
for unix:, one deadline across connect, request and reading the reply. Every
source's document is capped at MAX_BYTES (8 MiB; a snapshot is a few hundred
KB at most): a larger file, stdin or reply is an error, and a command is
killed as soon as its output passes the cap (its stderr keeps only its last
64 KiB). load_all runs at most MAX_WORKERS (8) sources at a time under one
shared deadline (a source that waited for a worker gets only what is left)
and refuses more than MAX_SOURCES (64). A file or stdin read that blocks (a
hung network mount, a FIFO nobody writes to) cannot be interrupted, but
load_all abandons it at the deadline and reports it as timed out, so a run
takes about `timeout` however many sources it has and whatever they do.

Every document goes through contract.validate_snapshot. Any failure raises
SourceError(spec, reason) with a one-line reason.
"""
import json
import os
import re
import socket
import subprocess
import selectors
import sys
import threading
import time

from . import contract

HOSTNAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}\Z")
COMMAND = ("token-usage", "snapshot", "--panes")
MAX_BYTES = 8 * 1024 * 1024
MAX_WORKERS = 8
MAX_SOURCES = 64


class TooManySources(ValueError):
    pass


def default_specs(environ=None):
    """$QUOTAWATCH_SOURCES (comma separated, blanks dropped), else ['local']."""
    env = (os.environ if environ is None else environ).get("QUOTAWATCH_SOURCES", "")
    return [s for s in (part.strip() for part in env.split(",")) if s] or ["local"]


class SourceError(Exception):
    def __init__(self, spec, reason):
        self.spec = spec
        self.reason = " ".join(str(reason).split())[:300] or "unknown error"
        super().__init__(f"{spec}: {self.reason}")


class OutputTooLarge(Exception):
    pass


STDERR_KEEP = 64 * 1024  # stderr is only mined for its last line


def run(argv, timeout, cap=None):
    """The default command runner: (returncode, stdout bytes, stderr bytes).

    stdout is read as it arrives and the child is killed as soon as it passes
    `cap` bytes (default MAX_BYTES): OutputTooLarge. stderr keeps only its
    last STDERR_KEEP bytes. Raises TimeoutError when the command outlives
    `timeout` (the child is killed) and OSError when it cannot be started.
    Tests inject a runner with the same (argv, timeout) shape.
    """
    cap = MAX_BYTES if cap is None else cap
    deadline = time.monotonic() + timeout
    p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    out, err = bytearray(), bytearray()
    try:
        with selectors.DefaultSelector() as sel:
            sel.register(p.stdout, selectors.EVENT_READ, out)
            sel.register(p.stderr, selectors.EVENT_READ, err)
            while sel.get_map():
                left = deadline - time.monotonic()
                if left <= 0:
                    raise TimeoutError
                for key, _ in sel.select(left):
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        sel.unregister(key.fileobj)
                        continue
                    key.data.extend(chunk)
                    if key.data is out and len(out) > cap:
                        raise OutputTooLarge
                    if key.data is err and len(err) > STDERR_KEEP:
                        del err[:-STDERR_KEEP]
        try:
            p.wait(max(0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            raise TimeoutError from None
    except BaseException:
        p.kill()
        p.wait()
        raise
    finally:
        p.stdout.close()
        p.stderr.close()
    return p.returncode, bytes(out), bytes(err)


def load(spec, timeout=20, *, runner=None, stdin=None):
    """Return a validated snapshot dict from `spec`, or raise SourceError."""
    try:
        raw = _fetch(spec, timeout, runner or run, stdin)
    except SourceError:
        raise
    except TimeoutError:
        raise SourceError(spec, f"timed out after {timeout:g}s") from None
    except OutputTooLarge:
        raise SourceError(spec, f"larger than {MAX_BYTES // (1024 * 1024)} MiB (command killed)") from None
    except OSError as e:
        raise SourceError(spec, getattr(e, "strerror", None) or str(e) or type(e).__name__) from None
    try:
        doc = json.loads(raw)
    except (ValueError, RecursionError) as e:  # UnicodeDecodeError is a ValueError
        raise SourceError(spec, f"invalid JSON: {e}") from None
    try:
        return contract.validate_snapshot(doc)
    except ValueError as e:
        raise SourceError(spec, f"contract violation: {e}") from None


GRACE_SECONDS = 0.5  # after the deadline, for a bounded source to report its own reason

# Sources whose worker is still running from an earlier load_all call (blocked
# on a hung mount, say): spec -> that worker thread. While it lives the spec is
# not started again, so `board --watch` keeps at most one thread per blocked
# source instead of adding one per refresh. The worker removes its own entry
# when it finally returns; its late result is discarded.
_busy = {}
_busy_lock = threading.Lock()


def load_all(specs, timeout=20, *, runner=None, stdin=None):
    """Load specs concurrently, at most MAX_WORKERS at a time, all under one
    deadline `timeout` seconds away: (snapshots, [(spec, reason)]) in spec
    order. Only SourceError is collected; anything else (a bug) propagates.
    More than MAX_SOURCES specs is TooManySources.

    Workers are daemon threads that the caller abandons at the deadline (plus
    GRACE_SECONDS): a source still running then, such as a file read blocked
    on a hung mount or a stdin nobody writes to, is reported as timed out and
    its thread is left behind. It cannot be interrupted, but it holds neither
    the caller nor the process's exit. While that thread lives, later calls do
    not start the same spec again: it is reported as "still blocked from an
    earlier attempt", so repeated calls keep one thread per blocked source."""
    if len(specs) > MAX_SOURCES:
        raise TooManySources(f"at most {MAX_SOURCES} sources, got {len(specs)}")
    deadline = time.monotonic() + timeout
    results = [None] * len(specs)
    with _busy_lock:
        stuck = {spec for spec, t in _busy.items() if t.is_alive()}
    for i, spec in enumerate(specs):
        if spec in stuck:
            results[i] = SourceError(spec, "still blocked from an earlier attempt")
    pending = [(i, spec) for i, spec in enumerate(specs) if spec not in stuck]
    done = threading.Condition()

    def worker():
        while True:
            with done:
                if not pending:
                    return
                i, spec = pending.pop(0)
            remaining = deadline - time.monotonic()
            me = threading.current_thread()
            with _busy_lock:
                _busy[spec] = me
            try:
                if remaining <= 0:  # waited for a worker until nothing was left
                    raise SourceError(spec, f"timed out after {timeout:g}s (waiting for a worker)")
                result = load(spec, remaining, runner=runner, stdin=stdin)
            except BaseException as e:  # handed to the caller: SourceError collected, bugs re-raised
                result = e
            finally:
                with _busy_lock:
                    if _busy.get(spec) is me:
                        del _busy[spec]
            with done:
                results[i] = result
                done.notify_all()

    for _ in range(min(MAX_WORKERS, len(pending))):
        threading.Thread(target=worker, daemon=True, name="quotawatch-source").start()
    with done:
        done.wait_for(lambda: all(r is not None for r in results),
                      max(0, deadline - time.monotonic()) + GRACE_SECONDS)
        finished = list(results)
    snaps, errors = [], []
    for spec, r in zip(specs, finished):
        if r is None:
            errors.append((spec, f"timed out after {timeout:g}s (still running; abandoned)"))
        elif isinstance(r, SourceError):
            errors.append((r.spec, r.reason))
        elif isinstance(r, BaseException):
            raise r
        else:
            snaps.append(r)
    return snaps, errors


def _fetch(spec, timeout, runner, stdin):
    if spec == "-":
        return _capped(spec, (stdin or sys.stdin.buffer).read(MAX_BYTES + 1))
    if spec == "local":
        return _command(spec, list(COMMAND), timeout, runner)
    kind, sep, rest = spec.partition(":")
    if sep and kind == "ssh":
        host, _, query = rest.partition("?")
        if not HOSTNAME.match(host):
            raise SourceError(spec, "not an acceptable host name")
        if query not in ("", "no-scan"):
            raise SourceError(spec, f"unknown option {query!r} (only ?no-scan)")
        connect = max(1, min(10, int(timeout)))
        argv = ["ssh", "-o", "BatchMode=yes", "-o", f"ConnectTimeout={connect}", "--", host, *COMMAND]
        if query:
            argv.append("--no-scan")
        return _command(spec, argv, timeout, runner)
    if sep and kind == "unix":
        return _unix_get(spec, rest, timeout)
    path = rest if sep and kind == "file" else spec
    with open(path, "rb") as f:
        return _capped(spec, f.read(MAX_BYTES + 1))


def _capped(spec, data):
    if len(data) > MAX_BYTES:
        raise SourceError(spec, f"larger than {MAX_BYTES // (1024 * 1024)} MiB")
    return data


def _command(spec, argv, timeout, runner):
    code, out, err = runner(argv, timeout)
    if code != 0:
        lines = [l for l in (err or b"").decode("utf-8", "replace").splitlines() if l.strip()]
        raise SourceError(spec, f"exit {code}: {lines[-1] if lines else 'no stderr'}")
    return _capped(spec, out)


def _unix_get(spec, path, timeout):
    """GET /v1/snapshot over the socket, as HTTP/1.0 so the server closes the
    connection after one reply (no chunked encoding), under one deadline and
    the MAX_BYTES cap."""
    deadline = time.monotonic() + timeout

    def left():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError
        return remaining

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(left())
        sock.connect(path)
        sock.settimeout(left())
        sock.sendall(b"GET /v1/snapshot HTTP/1.0\r\nHost: localhost\r\nAccept: application/json\r\n\r\n")
        data, want = b"", None
        while want is None or len(data) < want:
            sock.settimeout(left())
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk
            if len(data) > MAX_BYTES + 65536:  # body plus a generous allowance for headers
                raise SourceError(spec, f"reply larger than {MAX_BYTES // (1024 * 1024)} MiB")
            if want is None and b"\r\n\r\n" in data:
                head = data.split(b"\r\n\r\n", 1)[0]
                for line in head.split(b"\r\n")[1:]:
                    name, _, value = line.partition(b":")
                    if name.strip().lower() == b"content-length" and value.strip().isdigit():
                        want = len(head) + 4 + int(value.strip())
    head, sep, body = data.partition(b"\r\n\r\n")
    status = head.split(b"\r\n", 1)[0].split(None, 2)
    if not sep or len(status) < 2 or not status[0].startswith(b"HTTP/") or not status[1].isdigit():
        raise SourceError(spec, "not an HTTP reply")
    if status[1] != b"200":
        raise SourceError(spec, "HTTP " + b" ".join(status[1:]).decode("ascii", "replace"))
    return _capped(spec, body)

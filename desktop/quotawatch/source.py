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

`timeout` bounds a command's whole run, and each socket operation for unix:.
Files and stdin are read without a timeout.

Every document goes through contract.validate_snapshot. Any failure raises
SourceError(spec, reason) with a one-line reason.
"""
import http.client
import json
import os
import re
import socket
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor

from . import contract

HOSTNAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}\Z")
COMMAND = ("token-usage", "snapshot", "--panes")


def default_specs(environ=None):
    """$QUOTAWATCH_SOURCES (comma separated, blanks dropped), else ['local']."""
    env = (os.environ if environ is None else environ).get("QUOTAWATCH_SOURCES", "")
    return [s for s in (part.strip() for part in env.split(",")) if s] or ["local"]


class SourceError(Exception):
    def __init__(self, spec, reason):
        self.spec = spec
        self.reason = " ".join(str(reason).split())[:300] or "unknown error"
        super().__init__(f"{spec}: {self.reason}")


def run(argv, timeout):
    """The default command runner: (returncode, stdout bytes, stderr bytes).

    Raises TimeoutError when the command outlives `timeout` (the child is
    killed) and OSError when it cannot be started. Tests inject a runner with
    the same shape.
    """
    try:
        p = subprocess.run(argv, capture_output=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise TimeoutError from None
    return p.returncode, p.stdout, p.stderr


def load(spec, timeout=20, *, runner=None, stdin=None):
    """Return a validated snapshot dict from `spec`, or raise SourceError."""
    try:
        raw = _fetch(spec, timeout, runner or run, stdin)
    except SourceError:
        raise
    except TimeoutError:
        raise SourceError(spec, f"timed out after {timeout:g}s") from None
    except (OSError, http.client.HTTPException) as e:
        raise SourceError(spec, getattr(e, "strerror", None) or str(e) or type(e).__name__) from None
    try:
        doc = json.loads(raw)
    except (ValueError, RecursionError) as e:  # UnicodeDecodeError is a ValueError
        raise SourceError(spec, f"invalid JSON: {e}") from None
    try:
        return contract.validate_snapshot(doc)
    except ValueError as e:
        raise SourceError(spec, f"contract violation: {e}") from None


def load_all(specs, timeout=20, *, runner=None, stdin=None):
    """Load specs concurrently: (snapshots, [(spec, reason)]) in spec order.
    Only SourceError is collected; anything else (a bug) propagates."""
    with ThreadPoolExecutor(max_workers=max(1, len(specs))) as pool:
        futures = [pool.submit(load, spec, timeout, runner=runner, stdin=stdin) for spec in specs]
    snaps, errors = [], []
    for fut in futures:
        try:
            snaps.append(fut.result())
        except SourceError as e:
            errors.append((e.spec, e.reason))
    return snaps, errors


def _fetch(spec, timeout, runner, stdin):
    if spec == "-":
        return (stdin or sys.stdin.buffer).read()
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
        return f.read()


def _command(spec, argv, timeout, runner):
    code, out, err = runner(argv, timeout)
    if code != 0:
        lines = [l for l in (err or b"").decode("utf-8", "replace").splitlines() if l.strip()]
        raise SourceError(spec, f"exit {code}: {lines[-1] if lines else 'no stderr'}")
    return out


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path, timeout):
        super().__init__("localhost", timeout=timeout)
        self._path = path

    def connect(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        try:
            s.connect(self._path)
        except BaseException:
            s.close()
            raise
        self.sock = s


def _unix_get(spec, path, timeout):
    conn = _UnixConnection(path, timeout)
    try:
        conn.request("GET", "/v1/snapshot", headers={"Accept": "application/json"})
        resp = conn.getresponse()
        body = resp.read()
        if resp.status != 200:
            raise SourceError(spec, f"HTTP {resp.status} {resp.reason}")
        return body
    finally:
        conn.close()

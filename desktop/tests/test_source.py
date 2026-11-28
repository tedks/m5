import http.server
import io
import json
import os
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from unittest import mock

from helpers import A, at
from quotawatch import cli
from quotawatch import source
from quotawatch.source import SourceError, load

DESKTOP = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(A))))
with open(A, "rb") as _f:
    GOOD = _f.read()


class Runner:
    """Records argv; returns a canned (code, out, err) or raises."""

    def __init__(self, result=(0, GOOD, b""), exc=None):
        self.calls, self.result, self.exc = [], result, exc

    def __call__(self, argv, timeout):
        self.calls.append((argv, timeout))
        if self.exc:
            raise self.exc
        return self.result


class Handler(http.server.BaseHTTPRequestHandler):
    body, status = GOOD, 200

    def do_GET(self):
        self.server.paths.append(self.path)
        self.send_response(self.status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(self.body)))
        self.end_headers()
        self.wfile.write(self.body)

    def log_message(self, *args):
        pass

    def address_string(self):
        return "unix"


class UnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


class TestSpecs(unittest.TestCase):
    def test_file_and_bare_path(self):
        self.assertEqual(load("file:" + A)["host"], "agenthost-a")
        self.assertEqual(load(A)["host"], "agenthost-a")

    def test_stdin(self):
        self.assertEqual(load("-", stdin=io.BytesIO(GOOD))["host"], "agenthost-a")

    def test_local(self):
        r = Runner()
        self.assertEqual(load("local", 7, runner=r)["host"], "agenthost-a")
        self.assertEqual(r.calls, [(["token-usage", "snapshot", "--panes"], 7)])

    def test_ssh_argv(self):
        r = Runner()
        load("ssh:agenthost-a.local", 20, runner=r)
        load("ssh:agenthost-a?no-scan", 3, runner=r)
        self.assertEqual(r.calls[0][0], ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--",
                                         "agenthost-a.local", "token-usage", "snapshot", "--panes"])
        self.assertEqual(r.calls[1][0][4], "ConnectTimeout=3")
        self.assertEqual(r.calls[1][0][-2:], ["--panes", "--no-scan"])

    def test_hostile_hosts_rejected_without_running(self):
        r = Runner()
        for spec in ("ssh:-oProxyCommand=x", "ssh:", "ssh:a b", "ssh:a;id", "ssh:$(id)",
                     "ssh:user@host", "ssh:host?rm", "ssh:a\nb", "ssh:-", "ssh:a`id`"):
            with self.assertRaises(SourceError, msg=spec) as cm:
                load(spec, runner=r)
            self.assertEqual(cm.exception.spec, spec)
        self.assertEqual(r.calls, [])


class TestFailures(unittest.TestCase):
    def assertReason(self, spec, needle, **kw):
        with self.assertRaises(SourceError) as cm:
            load(spec, **kw)
        self.assertIn(needle, cm.exception.reason)
        self.assertNotIn("\n", cm.exception.reason)
        self.assertIn(spec, str(cm.exception))
        return cm.exception

    def test_nonzero_exit_reports_last_stderr_line(self):
        r = Runner(result=(255, b"", b"first\nssh: connect to host x: No route to host\n\n"))
        self.assertReason("ssh:x", "exit 255: ssh: connect to host x: No route to host", runner=r)
        self.assertReason("local", "exit 2: no stderr", runner=Runner(result=(2, b"", b"")))

    def test_runner_timeout(self):
        self.assertReason("ssh:x", "timed out after 20s", runner=Runner(exc=TimeoutError()))

    def test_missing_command(self):
        self.assertReason("local", "No such file", runner=Runner(exc=FileNotFoundError(2, "No such file or directory")))

    def test_default_runner_kills_on_timeout(self):
        with self.assertRaises(TimeoutError):
            source.run(["sleep", "5"], 0.2)

    def test_bad_json(self):
        self.assertReason("local", "invalid JSON", runner=Runner(result=(0, b"{not json", b"")))
        self.assertReason("local", "invalid JSON", runner=Runner(result=(0, b"\xff\xfe", b"")))
        self.assertReason("local", "invalid JSON", runner=Runner(result=(0, b"[" * 100000, b"")))

    def test_contract_violation(self):
        doc = json.loads(GOOD)
        doc["meters"][0]["used_percent"] = 140
        self.assertReason("local", "contract violation: $.meters[0].used_percent",
                              runner=Runner(result=(0, json.dumps(doc).encode(), b"")))
        doc["schema"] = "quota-snapshot/2"
        self.assertReason("local", "contract violation: $.schema",
                          runner=Runner(result=(0, json.dumps(doc).encode(), b"")))

    def test_missing_file(self):
        self.assertReason("file:/nonexistent/x.json", "No such file")


class TestUnixSocket(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "s")

    def tearDown(self):
        self.dir.cleanup()

    def serve(self, handler):
        server = UnixServer(self.path, handler)
        server.paths = []
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return server

    def test_get_snapshot(self):
        server = self.serve(Handler)
        self.assertEqual(load("unix:" + self.path, 5)["host"], "agenthost-a")
        self.assertEqual(server.paths, ["/v1/snapshot"])

    def test_http_error(self):
        self.serve(type("H", (Handler,), {"status": 503, "body": b"busy"}))
        with self.assertRaises(SourceError) as cm:
            load("unix:" + self.path, 5)
        self.assertIn("HTTP 503", cm.exception.reason)

    def test_no_listener(self):
        with self.assertRaises(SourceError):
            load("unix:" + self.path, 1)

    def test_silent_server_times_out(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(self.path)
        s.listen(1)
        self.addCleanup(s.close)
        with self.assertRaises(SourceError) as cm:
            load("unix:" + self.path, 0.3)
        self.assertIn("timed out", cm.exception.reason)


class TestBounds(unittest.TestCase):
    """Council round 1: one deadline for unix:, a size cap everywhere, a worker cap."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = os.path.join(self.dir.name, "s")

    def raw_server(self, reply):
        """A listener that, per connection, reads the request and calls reply(conn)."""
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(self.path)
        srv.listen(4)
        self.addCleanup(srv.close)

        def serve():
            while True:
                try:
                    conn, _ = srv.accept()
                except OSError:
                    return
                with conn:
                    try:
                        conn.recv(4096)
                        reply(conn)
                    except OSError:
                        pass
        threading.Thread(target=serve, daemon=True).start()

    def test_dripping_reply_is_cut_at_the_deadline(self):
        def drip(conn):  # a byte every 0.1 s for 3 s: each recv succeeds, the total does not
            conn.sendall(b"HTTP/1.0 200 OK\r\n\r\n")
            for _ in range(30):
                conn.sendall(b" ")
                time.sleep(0.1)
        self.raw_server(drip)
        start = time.monotonic()
        with self.assertRaises(SourceError) as cm:
            load("unix:" + self.path, 0.5)
        self.assertIn("timed out", cm.exception.reason)
        self.assertLess(time.monotonic() - start, 1.5)

    def test_oversized_reply(self):
        def big(conn):
            conn.sendall(b"HTTP/1.0 200 OK\r\n\r\n")
            chunk = b" " * 65536
            for _ in range(source.MAX_BYTES // len(chunk) + 4):
                conn.sendall(chunk)
        self.raw_server(big)
        with self.assertRaises(SourceError) as cm:
            load("unix:" + self.path, 10)
        self.assertIn("larger than 8 MiB", cm.exception.reason)

    def test_content_length_reply_without_close(self):
        def keep_open(conn):  # answers, then keeps the connection open for 3 s
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: %d\r\n\r\n" % len(GOOD) + GOOD)
            time.sleep(3)
        self.raw_server(keep_open)
        start = time.monotonic()
        self.assertEqual(load("unix:" + self.path, 5)["host"], "agenthost-a")
        self.assertLess(time.monotonic() - start, 1.5)

    def test_not_http(self):
        self.raw_server(lambda conn: conn.sendall(b"hello"))
        with self.assertRaises(SourceError) as cm:
            load("unix:" + self.path, 2)
        self.assertEqual(cm.exception.reason, "not an HTTP reply")

    def test_file_stdin_and_command_caps(self):
        big = os.path.join(self.dir.name, "big.json")
        with open(big, "wb") as f:
            f.truncate(source.MAX_BYTES + 1)
        for spec, kw in ((big, {}), ("-", {"stdin": io.BytesIO(b" " * (source.MAX_BYTES + 1))}),
                         ("local", {"runner": Runner(result=(0, b" " * (source.MAX_BYTES + 1), b""))})):
            with self.subTest(spec=spec), self.assertRaises(SourceError) as cm:
                load(spec, **kw)
            self.assertIn("larger than 8 MiB", cm.exception.reason)
        with open(big, "wb") as f:  # exactly the cap is still read (and fails as JSON, not size)
            f.write(b" " * source.MAX_BYTES)
        with self.assertRaises(SourceError) as cm:
            load(big)
        self.assertIn("invalid JSON", cm.exception.reason)

    def test_worker_cap_and_source_limit(self):
        lock, state = threading.Lock(), {"now": 0, "max": 0}

        def runner(argv, timeout):
            with lock:
                state["now"] += 1
                state["max"] = max(state["max"], state["now"])
            time.sleep(0.05)
            with lock:
                state["now"] -= 1
            return 0, GOOD, b""

        snaps, errors = source.load_all(["local"] * 20, runner=runner)
        self.assertEqual((len(snaps), errors), (20, []))
        self.assertEqual(state["max"], source.MAX_WORKERS)
        with self.assertRaises(source.TooManySources):
            source.load_all(["local"] * 65, runner=runner)


    def test_one_deadline_for_all_sources(self):
        seen = []

        def runner(argv, timeout):
            seen.append((time.monotonic(), timeout))
            time.sleep(0.3)
            return 0, GOOD, b""

        start = time.monotonic()
        snaps, errors = source.load_all(["local"] * 24, 0.5, runner=runner)
        # batch 1 (8) at 0 s gets ~0.5 s, batch 2 at ~0.3 s gets what is left, batch 3 at ~0.6 s gets none
        self.assertEqual(len(snaps), 16)
        self.assertEqual(len(errors), 8)
        self.assertTrue(all("waiting for a worker" in r for _, r in errors))
        late = [t for at_, t in seen if at_ - start > 0.2]
        self.assertTrue(late and all(t < 0.3 for t in late), seen)
        self.assertLess(time.monotonic() - start, 1.0)


class TestRound2Bounds(unittest.TestCase):
    """Council round 2: command output read incrementally; blocked sources abandoned."""

    def test_command_killed_when_output_passes_the_cap(self):
        start = time.monotonic()
        with self.assertRaises(source.OutputTooLarge):  # writes forever; must not be buffered whole
            source.run([sys.executable, "-c", "import sys\nwhile True: sys.stdout.write('x' * 65536)"],
                       10, cap=100_000)
        self.assertLess(time.monotonic() - start, 5)

    def test_load_reports_the_kill(self):
        with mock.patch.object(source, "MAX_BYTES", 1000), \
                mock.patch.object(source, "COMMAND", (sys.executable, "-c", "print('x' * 5000)")):
            with self.assertRaises(SourceError) as cm:
                load("local", 10)
        self.assertIn("command killed", cm.exception.reason)

    def test_stderr_is_bounded(self):
        code, out, err = source.run(
            [sys.executable, "-c", "import sys\nsys.stderr.write('e' * 1_000_000 + '\\nlast line\\n')"], 10)
        self.assertEqual(code, 0)
        self.assertLessEqual(len(err), source.STDERR_KEEP)
        self.assertTrue(err.endswith(b"last line\n"))

    def fifo(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        path = os.path.join(d.name, "fifo")
        os.mkfifo(path)

        def release():  # let the abandoned reader thread finish: open for writing, then close
            try:
                os.close(os.open(path, os.O_WRONLY | os.O_NONBLOCK))
            except OSError:
                pass
        self.addCleanup(release)
        return path

    def test_blocked_file_source_is_abandoned_at_the_deadline(self):
        path = self.fifo()
        start = time.monotonic()
        snaps, errors = source.load_all(["file:" + path, A], 0.5)
        self.assertLess(time.monotonic() - start, 0.5 + source.GRACE_SECONDS + 0.5)
        self.assertEqual([s["host"] for s in snaps], ["agenthost-a"])
        self.assertEqual(errors, [("file:" + path, "timed out after 0.5s (still running; abandoned)")])

    def test_bar_returns_with_a_blocked_source(self):
        path = self.fifo()
        out = io.StringIO()
        start = time.monotonic()
        code = cli.main(["bar", "--source", "file:" + path, "--timeout", "0.5",
                         "--now", "2026-11-28T08:00:00Z"], out=out)
        self.assertLess(time.monotonic() - start, 2)
        self.assertEqual((code, out.getvalue()),
                         (0, "quota ? ~ " + cli.bar.clock_text(at("2026-11-28T08:00:00Z")) + "\n"))

    def test_process_exits_with_a_thread_still_blocked(self):
        path = self.fifo()
        code = ("import sys; from quotawatch import source\n"
                "snaps, errors = source.load_all(['file:' + sys.argv[1]], 0.3)\n"
                "print(errors[0][1])\n")
        start = time.monotonic()
        p = subprocess.run([sys.executable, "-c", code, path], cwd=DESKTOP, capture_output=True, text=True, timeout=10)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("abandoned", p.stdout)
        self.assertLess(time.monotonic() - start, 5)


    def test_repeated_calls_keep_one_thread_per_blocked_source(self):
        # council round 3: board --watch must not add a thread per refresh
        path = self.fifo()
        spec = "file:" + path
        before = set(threading.enumerate())
        results = [source.load_all([spec], 0.3) for _ in range(3)]
        new = [t for t in threading.enumerate() if t not in before and t.is_alive()]
        self.assertEqual(len(new), 1, new)
        self.assertEqual(results[0], ([], [(spec, "timed out after 0.3s (still running; abandoned)")]))
        for later in results[1:]:
            self.assertEqual(later, ([], [(spec, "still blocked from an earlier attempt")]))
        # a writer opens and closes the FIFO: the old reader gets EOF, its late result is discarded
        stuck = source._busy[spec]
        os.close(os.open(path, os.O_WRONLY | os.O_NONBLOCK))
        stuck.join(5)
        self.assertFalse(stuck.is_alive())
        self.assertNotIn(spec, source._busy)

        def write():
            with open(path, "wb") as f:  # blocks until the next call opens it for reading
                f.write(GOOD)
        threading.Thread(target=write, daemon=True).start()
        snaps, errors = source.load_all([spec], 5)  # starts fresh and loads normally
        self.assertEqual(([s["host"] for s in snaps], errors), (["agenthost-a"], []))


if __name__ == "__main__":
    unittest.main()

import contextlib
from datetime import timedelta, timezone
import io
import json
import os
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

from helpers import A, B, at
from quotawatch import cli

NOW = ["--now", "2026-11-28T08:00:30Z"]


def failing(argv, timeout):
    return 255, b"", b"ssh: Could not resolve hostname\n"


class TestCli(unittest.TestCase):
    def run_cli(self, argv, **kw):
        out = io.StringIO()
        code = cli.main(argv + NOW, out=out, tz=kw.pop("tz", timezone.utc), **kw)
        return code, out.getvalue()

    def test_bar_stdout_golden(self):
        code, out = self.run_cli(["bar", "--source", A, "--source", "file:" + B])
        self.assertEqual((code, out), (0, "C 5h 91% 1h59m · X wk 15% 5d17h · G 3p 100% 3d13h !2 ~ Sat 08:00\n"))

    def test_bar_no_clock_and_zone(self):
        code, out = self.run_cli(["bar", "--no-clock", "--source", A])
        self.assertEqual(out, "C 5h 91% 1h59m · X wk 15% 5d17h · G 3p 100% 3d13h !2\n")
        code, out = self.run_cli(["bar", "--source", A], tz=timezone(timedelta(hours=-8)))
        self.assertTrue(out.endswith("!2 Sat 00:00\n"), out)

    def test_bar_write_all_failed_still_writes(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "q", "i3status")
            code, out = self.run_cli(["bar", "--write", path, "--source", "ssh:a", "--source", "ssh:b"],
                                     runner=failing)
            self.assertEqual((code, out), (0, ""))
            with open(path) as f:
                self.assertEqual(f.read(), "quota ? ~ Sat 08:00")

    def test_bar_write_default_path(self):
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"XDG_RUNTIME_DIR": d}):
            self.assertEqual(self.run_cli(["bar", "--write", "--source", A])[0], 0)
            with open(os.path.join(d, "quotawatch", "i3status")) as f:
                self.assertTrue(f.read().startswith("C 5h 91%"))

    def test_bar_write_replaces_line_when_rendering_raises(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "i3status")
            with mock.patch("quotawatch.bar.segment", side_effect=RuntimeError("bug")):
                with self.assertRaises(RuntimeError):
                    self.run_cli(["bar", "--write", path, "--source", A])
            with open(path) as f:
                self.assertEqual(f.read(), "quota ? ~ Sat 08:00")

    def test_snapshot_and_board_exit_codes(self):
        code, out = self.run_cli(["snapshot", "--source", "ssh:a"], runner=failing)
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["failed"][0]["source"], "ssh:a")
        self.assertEqual(self.run_cli(["board", "--source", "ssh:a"], runner=failing)[0], 1)
        code, out = self.run_cli(["snapshot", "--source", A, "--source", "ssh:a"], runner=failing)
        self.assertEqual(code, 0)
        self.assertEqual(len(json.loads(out)["meters"]), 6)

    def test_sources_from_environment(self):
        calls = []

        def runner(argv, timeout):
            calls.append(argv)
            return failing(argv, timeout)

        with mock.patch.dict(os.environ, {"QUOTAWATCH_SOURCES": " ssh:x , ,local"}):
            self.run_cli(["snapshot"], runner=runner)
        self.assertEqual(sorted(c[0] for c in calls), ["ssh", "token-usage"])
        with mock.patch.dict(os.environ, {}, clear=True):
            calls.clear()
            self.run_cli(["snapshot"], runner=runner)
        self.assertEqual(calls, [["token-usage", "snapshot", "--panes"]])

    def test_too_many_sources_is_a_usage_error_and_bar_still_writes(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "i3status")
            argv = ["bar", "--write", path] + ["--source", "ssh:a"] * 65
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                code, _ = self.run_cli(argv, runner=failing)
            self.assertEqual(code, 2)
            self.assertIn("at most 64 sources, got 65", err.getvalue())
            with open(path) as f:
                self.assertEqual(f.read(), "quota ? ~ Sat 08:00")

    def test_stdin_source(self):
        with open(A, "rb") as f:
            code, out = self.run_cli(["snapshot", "--source", "-"], stdin=io.BytesIO(f.read()))
        self.assertEqual(json.loads(out)["hosts"][0]["host"], "agenthost-a")


class TestBleThroughLoader(unittest.TestCase):
    """quotawatch ble lines takes the same --source specs, merged (integration)."""

    def run_ble(self, argv, **kw):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stderr(err):
            code = cli.main(["ble", "lines"] + argv + NOW, out=out, **kw)
        return code, out.getvalue(), err.getvalue()

    def test_two_hosts_merged(self):
        code, out, _ = self.run_ble(["--source", A, "--source", "file:" + B])
        self.assertEqual((code, out), (0, "Claude 5h:91:100:%\nClaude wk:63:100:%\nClaude wk Fable:66:100:%\n"
                                          "Codex wk:15:100:%\nAgy 3p:100:100:%\n"))

    def test_ssh_source_and_partial_failure(self):
        with open(B, "rb") as f:
            body = f.read()

        def runner(argv, timeout):
            return (0, body, b"") if "hostb" in argv else (255, b"", b"ssh: no route\n")

        code, out, err = self.run_ble(["--source", "ssh:hostb", "--source", "ssh:hostc"], runner=runner)
        self.assertEqual((code, out), (0, "Claude wk:63:100:%\nCodex wk:14:100:%\n"))
        self.assertIn("ssh:hostc: exit 255: ssh: no route", err)

    def test_all_failed_and_default_sources(self):
        with mock.patch.dict(os.environ, {"QUOTAWATCH_SOURCES": "ssh:x"}):
            code, out, err = self.run_ble([], runner=failing)
        self.assertEqual((code, out), (1, ""))
        self.assertIn("ssh:x: exit 255", err)
        self.assertIn("no source could be read", err)


def fake_connect(written, timeouts=None, on_connect=None):
    """A stand-in for ble._bleak_connect: no bleak, no radio. on_connect runs
    while 'scanning and connecting', before the payload is asked for."""
    def connect(address, timeout):
        if timeouts is not None:
            timeouts.append(timeout)

        @contextlib.asynccontextmanager
        async def session():
            if on_connect:
                on_connect()

            async def write(body):
                written.append(body)
            yield write
        return session()
    return connect


class TestBleSendDeadline(unittest.TestCase):
    """Council rounds 1-3: --timeout bounds the whole send, with the write's reserve set aside."""

    def run_send(self, delay, timeout, sources=("ssh:h",)):
        with open(A, "rb") as f:
            body = f.read()

        def runner(argv, t):
            time.sleep(delay)
            return 0, body, b""

        written, timeouts, err = [], [], io.StringIO()
        argv = ["ble", "send", "--timeout", str(timeout)] + [a for s in sources for a in ("--source", s)] + NOW
        with mock.patch("quotawatch.ble._bleak_connect", fake_connect(written, timeouts)), \
                contextlib.redirect_stderr(err):
            code = cli.main(argv, runner=runner, out=io.StringIO())
        return code, written, timeouts, err.getvalue()

    def fake_clock_send(self, timeout, overrun=0.0):
        """ble send under a fake monotonic clock; loading takes its whole share plus
        load_all's grace (the worst it may do), plus `overrun` beyond that."""
        from quotawatch import ble, source
        clock, loads, written, timeouts = [1000.0], [], [], []

        def load_view(args, timeout):
            loads.append(timeout)
            clock[0] += timeout + source.GRACE_SECONDS + overrun
            return merge_view(at("2026-11-28T08:00:00Z"))

        err = io.StringIO()
        with mock.patch.object(ble, "_monotonic", lambda: clock[0]), \
                mock.patch.object(ble, "_load_view", load_view), \
                mock.patch.object(ble, "_bleak_connect", fake_connect(written, timeouts)), \
                contextlib.redirect_stderr(err):
            code = cli.main(["ble", "send", "--timeout", str(timeout)] + NOW, out=io.StringIO())
        return code, loads, written, timeouts, err.getvalue()

    def test_write_gets_at_least_the_reserve(self):
        # council round 4: even when loading uses its share and all of load_all's grace
        from quotawatch import ble
        for timeout in (ble._min_timeout(), 6.6, 7, 20):
            code, loads, written, timeouts, err = self.fake_clock_send(timeout)
            with self.subTest(timeout=timeout):
                self.assertEqual((code, len(written)), (0, 1), err)
                self.assertGreaterEqual(timeouts[0], ble.MIN_WRITE_SECONDS)
        _, loads, _, timeouts, _ = self.fake_clock_send(20)
        self.assertAlmostEqual(loads[0], 20 - 5 - 0.5 - 0.1)
        self.assertAlmostEqual(timeouts[0], 5.1)

    def test_loading_that_overruns_its_share_starts_no_scan(self):
        code, _, written, timeouts, err = self.fake_clock_send(20, overrun=0.2)
        self.assertEqual((code, written, timeouts), (1, [], []))
        self.assertIn("4.9s left, the write needs 5s; nothing sent", err)

    def test_timeout_too_small_for_the_reserve_is_a_usage_error(self):
        code, _, written, _, err = self.fake_clock_send(6.5)
        self.assertEqual((code, written), (2, []))
        self.assertIn("--timeout must be at least 6.6s (5s are reserved for the write)", err)

    def test_slow_source_is_dropped_and_the_rest_is_sent(self):
        # council round 3, with real time: [fixture file, slow source]
        start = time.monotonic()
        code, written, timeouts, err = self.run_send(4, 7.5, sources=(B, "ssh:slow"))
        self.assertEqual(code, 0, err)
        self.assertEqual(written[0].decode(), "Claude wk:63:100:%\nCodex wk:14:100:%")
        self.assertIn("ssh:slow: timed out after 1.9s", err)
        self.assertGreaterEqual(timeouts[0], 5)
        self.assertLess(time.monotonic() - start, 3.5)


def merge_view(now):
    from quotawatch.merge import merge
    from helpers import fixture
    return merge([fixture(A)], [], now)


class TestClockAfterLoading(unittest.TestCase):
    """Council round 2: the render clock is read after the sources load."""

    def slow_source(self, until):
        """A fake clock at 08:00 and a runner that 'takes' until `until` to load host a."""
        with open(A, "rb") as f:
            body = f.read()
        clock = [at("2026-11-28T08:00:00Z")]

        def runner(argv, timeout):
            clock[0] = at(until)
            return 0, body, b""
        return clock, runner

    def bar(self, until):
        clock, runner = self.slow_source(until)
        out = io.StringIO()
        with mock.patch("quotawatch.merge.utcnow", lambda: clock[0]):
            cli.main(["bar", "--source", "local"], runner=runner, out=out, tz=timezone.utc)
        return out.getvalue()

    def test_bar_past_a_reset_during_loading(self):
        line = self.bar("2026-11-28T10:00:30Z")  # the 5h window reset at 10:00
        self.assertNotIn("5h 91%", line)
        self.assertTrue(line.rstrip().endswith(" Sat 10:00"), line)

    def test_bar_past_the_stale_boundary_during_loading(self):
        line = self.bar("2026-11-28T13:19:01Z")  # Codex weekly observed 07:19:00
        self.assertIn("X ?", line)

    def test_board_and_snapshot_too(self):
        for cmd in ("board", "snapshot"):
            clock, runner = self.slow_source("2026-11-28T10:00:30Z")
            out = io.StringIO()
            with mock.patch("quotawatch.merge.utcnow", lambda: clock[0]):
                cli.main([cmd, "--source", "local"], runner=runner, out=out)
            text = out.getvalue()
            if cmd == "snapshot":
                self.assertEqual(json.loads(text)["now"], "2026-11-28T10:00:30Z")
            else:
                self.assertIn("Claude 5h           –", text)

    def test_ble_lines_and_send(self):
        for argv in (["ble", "lines", "--source", "local"],
                     ["ble", "send", "--source", "local", "--timeout", "20"]):
            clock, runner = self.slow_source("2026-11-28T10:00:30Z")
            sent, out = [], io.StringIO()
            with mock.patch("quotawatch.ble._now", lambda: clock[0]), \
                    mock.patch("quotawatch.ble._bleak_connect", fake_connect(sent)), \
                    contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(cli.main(argv, runner=runner, out=out), 0)
            written = out.getvalue() if argv[1] == "lines" else sent[0].decode()
            self.assertNotIn("Claude 5h", written)
            self.assertIn("Claude wk:62", written)

    def test_ble_send_reads_the_clock_at_the_write(self):
        # council round 3: the reset happens while scanning and connecting, after loading
        clock, runner = self.slow_source("2026-11-28T08:00:00Z")  # loading takes no time
        written = []

        def connected():
            clock[0] = at("2026-11-28T10:00:30Z")  # the 5h window reset at 10:00

        with mock.patch("quotawatch.ble._now", lambda: clock[0]), \
                mock.patch("quotawatch.ble._bleak_connect", fake_connect(written, on_connect=connected)), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(["ble", "send", "--source", "local"], runner=runner, out=io.StringIO()), 0)
        body = written[0].decode()
        self.assertNotIn("Claude 5h", body)
        self.assertIn("Claude wk:62", body)


class TestOptionalModules(unittest.TestCase):
    # mock.patch.dict restores sys.modules; never pop real modules here, or a
    # later test holding the old module sees a second copy of its classes.

    def test_registers_fake_module(self):
        fake = types.ModuleType("quotawatch.scrape")

        def register(sub):
            p = sub.add_parser("scrape")
            p.set_defaults(func=lambda args: 7)

        fake.register = register
        with mock.patch.dict(sys.modules, {"quotawatch.scrape": fake, "quotawatch.ble": None}):
            self.assertEqual(cli.main(["scrape"]), 7)

    def test_missing_and_import_error_skipped(self):
        real = cli.importlib.import_module

        def fake_import(name):
            if name == "quotawatch.scrape":
                raise ModuleNotFoundError("No module named 'quotawatch.scrape'", name=name)
            if name == "quotawatch.ble":
                raise ImportError("No module named 'bleak'")
            return real(name)

        with mock.patch.object(cli.importlib, "import_module", fake_import):
            parser = cli.build_parser()
        self.assertEqual(parser.parse_args(["bar"]).command, "bar")

    def test_other_errors_propagate(self):
        with mock.patch.object(cli.importlib, "import_module", side_effect=SyntaxError("broken")):
            with self.assertRaises(SyntaxError):
                cli.build_parser()

    def test_module_without_register_ignored(self):
        with mock.patch.dict(sys.modules, {"quotawatch.scrape": types.ModuleType("quotawatch.scrape"),
                                           "quotawatch.ble": None}):
            cli.build_parser()


if __name__ == "__main__":
    unittest.main()

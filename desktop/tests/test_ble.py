"""Tests for quotawatch.ble. Never imports or calls bleak, never touches a radio."""
import contextlib
import copy
import io
import json
import pathlib
import re
import struct
import sys
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from quotawatch import ble, contract

FIXTURES = pathlib.Path(__file__).parent / "fixtures"
NOW = datetime(2026, 11, 28, 8, 0, 0, tzinfo=timezone.utc)


def fixture(name):
    return contract.validate_snapshot(json.loads((FIXTURES / name).read_text()))


def meter(id_, label, used, window=None, resets="2026-12-02T10:00:00Z", expired=False):
    return {"id": id_, "provider": id_.split(".")[0], "label": label,
            "window_minutes": window, "used_percent": used, "resets_at": resets,
            "observed_at": "2026-11-28T07:00:00Z", "age_seconds": 3600,
            "expired": expired, "seconds_to_reset": None if expired else 1,
            "allowance_pct_per_hour": None, "burn_pct_per_hour": None,
            "exhausts_before_reset": None, "source": "test"}


def snap(*meters):
    return {"meters": list(meters)}


# --- a Python model of firmware/src/main.cpp parseQuotaData ---------------

def f32(x):
    return struct.unpack("<f", struct.pack("<f", x))[0]


_FLOAT = re.compile(r"\s*([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)")


def firmware_parse(data):
    """What parseQuotaData leaves in quotas[], as (name, used, limit, unit) tuples.

    Mirrors main.cpp: copy at most 511 bytes and stop at a NUL (c_str), split
    on '\\n' skipping empty tokens (strtok_r), keep at most MAX_QUOTAS rows,
    and accept a row only when sscanf("%15[^:]:%f:%f:%7s") fills all four.
    %[ does not skip whitespace and needs one or more chars; %f and %s skip
    leading whitespace; %7s reads up to 7 non-whitespace chars and ignores the
    rest of the line. Covers the decimal floats a writer sends, not nan/inf/hex.
    """
    buf = data[:511].split(b"\0", 1)[0].decode("latin-1")
    rows = []
    for line in (t for t in buf.split("\n") if t):
        if len(rows) >= 12:
            break
        m = re.match(r"([^:]{1,15}):", line)
        if not m:
            continue
        rest = line[m.end():]
        u = _FLOAT.match(rest)
        if not u or not rest[u.end():].startswith(":"):
            continue
        rest = rest[u.end() + 1:]
        lim = _FLOAT.match(rest)
        if not lim or not rest[lim.end():].startswith(":"):
            continue
        unit = re.match(r"\s*(\S{1,7})", rest[lim.end() + 1:])
        if not unit:
            continue
        rows.append((m.group(1), f32(float(u.group(1))), f32(float(lim.group(1))), unit.group(1)))
    return rows


def firmware_text(row):
    """The right-hand text drawQuotaRow prints for a '%' row."""
    _, used, limit, _ = row
    pct = f32(used / limit) if limit > 0 else 0.0
    pct = min(pct, 1.0)
    return f"{int(f32(pct * 100))}%"


class FirmwareModelTest(unittest.TestCase):
    """The model itself, on rows whose fate in main.cpp is clear by reading it."""

    def test_model(self):
        self.assertEqual(firmware_parse(b"Claude:17:100:%\nCodex:42.0:100.0:%"),
                         [("Claude", 17.0, 100.0, "%"), ("Codex", 42.0, 100.0, "%")])
        self.assertEqual(firmware_parse(b"0123456789abcdef:1:100:%"), [])  # 16-char name
        self.assertEqual(firmware_parse(b"a:b:1:100:%"), [])  # ':' in name shifts fields
        self.assertEqual(firmware_parse(b"x:1:100:"), [])     # empty unit
        self.assertEqual(len(firmware_parse(b"\n".join([b"r:1:100:%"] * 14))), 12)


class GoldenTest(unittest.TestCase):
    def test_host_a(self):
        self.assertEqual(ble.lines(fixture("snapshot-host-a.json"), NOW), [
            "Claude 5h:91:100:%",
            "Claude wk:62:100:%",
            "Claude wk Fable:66:100:%",
            "Codex wk:15:100:%",
            "Agy 3p:100:100:%",
        ])

    def test_host_b(self):
        self.assertEqual(ble.lines(fixture("snapshot-host-b.json"), NOW),
                         ["Claude wk:63:100:%", "Codex wk:14:100:%"])

    def test_round_trip_through_firmware(self):
        for name in ("snapshot-host-a.json", "snapshot-host-b.json"):
            wire = ble.lines(fixture(name), NOW)
            rows = firmware_parse(ble.payload(wire))
            self.assertEqual([f"{n}:{int(u)}:{int(l)}:{unit}" for n, u, l, unit in rows], wire)


class SelectionTest(unittest.TestCase):
    def test_order_five_hour_then_weekly_then_other_then_id(self):
        s = snap(meter("google.third_party", "Agy", 1),
                 meter("openai", "Codex wk", 2, 10080),
                 meter("openai.secondary", "Codex 5h", 3, 300),
                 meter("anthropic.seven_day", "Claude wk", 4, 10080),
                 meter("anthropic.five_hour", "Claude 5h", 5, 300),
                 meter("github.actions", "Actions", 6, 43200))
        self.assertEqual([l.split(":")[0] for l in ble.lines(s, NOW)],
                         ["Claude 5h", "Codex 5h", "Claude wk", "Codex wk", "Actions", "Agy"])

    def test_limit(self):
        s = snap(*[meter(f"openai.m{i:02d}", f"M{i}", i) for i in range(14)])
        self.assertEqual(len(ble.lines(s, NOW)), 6)
        self.assertEqual(ble.lines(s, NOW, limit=2), ["M0:0:100:%", "M1:1:100:%"])
        self.assertEqual(len(ble.lines(s, NOW, limit=12)), 12)
        self.assertEqual(ble.lines(s, NOW, limit=0), [])
        for bad in (13, -1, True, 2.0):
            with self.assertRaises(ValueError):
                ble.lines(s, NOW, limit=bad)

    def test_expired_and_null_dropped(self):
        s = snap(meter("openai", "Flagged", None, expired=True),
                 meter("openai.a", "Null", None),
                 meter("openai.b", "Passed", 50, resets="2026-11-28T07:59:59Z"),
                 meter("openai.c", "AtNow", 50, resets="2026-11-28T08:00:00Z"),
                 meter("openai.d", "NoReset", 7, resets=None),
                 meter("openai.e", "Bad", float("nan")),
                 meter("openai.f", "Live", 8))
        self.assertEqual(ble.lines(s, NOW), ["NoReset:7:100:%", "Live:8:100:%"])

    def test_reset_passing_after_snapshot(self):
        a = fixture("snapshot-host-a.json")
        later = datetime(2026, 11, 28, 10, 0, 1, tzinfo=timezone.utc)
        self.assertNotIn("Claude 5h:91:100:%", ble.lines(a, later))
        self.assertIn("Claude 5h:91:100:%", ble.lines(a, NOW))

    def test_stale_boundary(self):
        # observed_at is 07:00:00; contract.STALE_SECONDS is 6 h.
        s = snap(meter("openai", "Codex wk", 15, 10080))
        edge = datetime(2026, 11, 28, 13, 0, 0, tzinfo=timezone.utc)
        self.assertEqual(ble.lines(s, edge), ["Codex wk:15:100:%"])          # exactly 6 h
        self.assertEqual(ble.lines(s, edge + timedelta(seconds=1)), [])       # 6 h 1 s

    def test_stale_fixture_meter(self):
        # Agy 3p was observed 06:09:52 and has the latest reset of host a.
        a = fixture("snapshot-host-a.json")
        edge = datetime(2026, 11, 28, 12, 9, 52, tzinfo=timezone.utc)
        self.assertIn("Agy 3p:100:100:%", ble.lines(a, edge))
        self.assertNotIn("Agy 3p:100:100:%", ble.lines(a, edge + timedelta(seconds=1)))

    def test_unparsable_observed_at_fails_closed(self):
        for bad in (None, "", "2026-11-28 07:00:00", "2026-11-28T07:00:00+00:00", 5):
            with self.subTest(observed_at=bad):
                m = meter("openai", "Codex wk", 15)
                m["observed_at"] = bad
                self.assertEqual(ble.lines(snap(m), NOW), [])

    def test_naive_now_rejected(self):
        with self.assertRaises(ValueError):
            ble.lines(snap(), datetime(2026, 11, 28))


class NameTest(unittest.TestCase):
    HOSTILE = ["Claude:5h", "a\nb:9:100:%", "Cläude", "\U0001f600 wk", "tab\there",
               "nul\0x", "0123456789abcdefghij", ":", "", "   ", "x\r", "\x7f"]

    def test_hostile_labels_never_reach_the_wire(self):
        for label in self.HOSTILE:
            with self.subTest(label=label):
                (line,) = ble.lines(snap(meter("openai", label, 40)), NOW)
                self.assertRegex(line, ble.WIRE_LINE)
                name = line.rsplit(":", 3)[0]
                self.assertTrue(1 <= len(name) <= 15)
                self.assertNotIn(":", name)
                self.assertTrue(all(" " <= c <= "~" for c in name))
                rows = firmware_parse(ble.payload([line]))
                self.assertEqual(rows, [(name, 40.0, 100.0, "%")])

    def test_specific_replacements(self):
        self.assertEqual(ble.wire_name("Claude:5h", "x"), "Claude?5h")
        self.assertEqual(ble.wire_name("Cläude", "x"), "Cl?ude")
        self.assertEqual(ble.wire_name("0123456789abcdefghij", "x"), "0123456789abcde")
        self.assertEqual(ble.wire_name("", "openai.secondary"), "openai.secondar")
        self.assertEqual(ble.wire_name(None, None), "?")

    def test_payload_rejects_unsafe_lines(self):
        for line in ["a:b:1:100:%", "x" * 16 + ":1:100:%", "x:1:100:", "x:1:100:% %",
                     "ä:1:100:%", "x:1e3:100:%", "x:nan:100:%", "a\nb:1:100:%", 5]:
            with self.subTest(line=line), self.assertRaises(ValueError):
                ble.payload([line])


class RoundingTest(unittest.TestCase):
    def one(self, used):
        (line,) = ble.lines(snap(meter("openai", "M", used)), NOW)
        return line

    def test_half_up(self):
        self.assertEqual(self.one(42.5), "M:43:100:%")
        self.assertEqual(self.one(42.49), "M:42:100:%")
        self.assertEqual(self.one(0.5), "M:1:100:%")
        self.assertEqual(self.one(0.4), "M:0:100:%")

    def test_99_6_renders_as_100(self):
        line = self.one(99.6)
        self.assertEqual(line, "M:100:100:%")
        self.assertEqual(firmware_text(firmware_parse(ble.payload([line]))[0]), "100%")

    def test_used_never_exceeds_limit(self):
        self.assertEqual(self.one(100), "M:100:100:%")
        self.assertEqual(self.one(250), "M:100:100:%")  # unvalidated input
        self.assertEqual(self.one(-3), "M:0:100:%")

    def test_firmware_display_of_every_percent(self):
        # drawQuotaRow prints (int)(used/limit*100) in float32. Known firmware
        # behaviour, not changed here: 53 and 59 display one lower.
        shown = {p: firmware_text(firmware_parse(ble.payload([f"M:{p}:100:%"]))[0])
                 for p in range(101)}
        wrong = sorted(p for p, t in shown.items() if t != f"{p}%")
        self.assertEqual(wrong, [53, 59])


class PayloadTest(unittest.TestCase):
    def test_framing_matches_phone(self):
        self.assertEqual(ble.payload(["A:1:100:%", "B:2:100:%"]), b"A:1:100:%\nB:2:100:%")
        self.assertEqual(ble.payload([]), b"")
        self.assertEqual(firmware_parse(b""), [])

    def test_worst_case_fits(self):
        s = snap(*[meter(f"openai.m{i:02d}", "W" * 40, 100) for i in range(20)])
        data = ble.payload(ble.lines(s, NOW, limit=ble.MAX_QUOTAS))
        self.assertLessEqual(len(data), ble.MAX_PAYLOAD)
        self.assertEqual(len(firmware_parse(data)), 12)

    def test_bounds(self):
        with self.assertRaises(ValueError):
            ble.payload(["A:1:100:%"] * 13)
        long_line = "N" * 15 + ":" + "1" * 300 + ":" + "2" * 300 + ":%"
        self.assertGreater(len(long_line), ble.MAX_PAYLOAD)
        with self.assertRaises(ValueError):
            ble.payload([long_line])


class SendTest(unittest.TestCase):
    def test_missing_bleak(self):
        with mock.patch.dict(sys.modules, {"bleak": None}):
            with self.assertRaisesRegex(ble.BleError, "bleak"):
                ble.send(b"A:1:100:%")

    def test_send_takes_bytes_or_a_callable_called_at_the_write(self):
        import contextlib
        events = []

        def connect(address, timeout):
            @contextlib.asynccontextmanager
            async def session():
                events.append("connected")

                async def write(body):
                    events.append(("write", body))
                yield write
            return session()

        ble.send(b"A:1:100:%", connect=connect)
        ble.send(lambda: (events.append("built"), b"B:2:100:%")[1], connect=connect)
        self.assertEqual(events, ["connected", ("write", b"A:1:100:%"),
                                  "connected", "built", ("write", b"B:2:100:%")])
        with self.assertRaises(ble.BleError):  # an oversized late payload is still refused
            ble.send(lambda: b"x" * 512, connect=connect)

    def test_rejects_oversized_before_import(self):
        with mock.patch.dict(sys.modules, {"bleak": None}):
            with self.assertRaises(ValueError):
                ble.send(b"x" * 512)
            with self.assertRaises(ValueError):
                ble.send("A:1:100:%")


class CliTest(unittest.TestCase):
    def run_main(self, argv, stdin=""):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch.object(sys, "stdin", io.StringIO(stdin)), \
                mock.patch.object(ble, "_now", return_value=NOW):
            code = ble.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_lines_file_and_stdin(self):
        path = str(FIXTURES / "snapshot-host-b.json")
        expected = "Claude wk:63:100:%\nCodex wk:14:100:%\n"
        self.assertEqual(self.run_main(["lines", path]), (0, expected, ""))
        self.assertEqual(self.run_main(["ble", "lines", "--source", path])[:2], (0, expected))
        self.assertEqual(self.run_main(["lines", "-"], (FIXTURES / "snapshot-host-b.json")
                                       .read_text())[:2], (0, expected))

    def test_invalid_snapshot(self):
        bad = copy.deepcopy(json.loads((FIXTURES / "snapshot-host-b.json").read_text()))
        bad["schema"] = "quota-snapshot/2"
        code, out, err = self.run_main(["lines", "-"], json.dumps(bad))
        self.assertEqual((code, out), (1, ""))
        self.assertIn("schema", err)

    def test_send_without_bleak(self):
        with mock.patch.dict(sys.modules, {"bleak": None}):
            code, _, err = self.run_main(["send", str(FIXTURES / "snapshot-host-b.json")])
        self.assertEqual(code, 1)
        self.assertIn("bleak", err)

    def test_through_a_cli_style_caller(self):
        # What cli.py does: register on its subparsers, then set runner/stdin/out
        # on args and call args.func(args). --now and the streams are honoured.
        import argparse
        parser = argparse.ArgumentParser()
        ble.register(parser.add_subparsers(dest="command"))
        text = (FIXTURES / "snapshot-host-a.json").read_text()
        cases = [
            (["ble", "lines", "--source", "-", "--now", "2026-11-28T08:00:00Z"],
             "Claude 5h:91:100:%\nClaude wk:62:100:%\nClaude wk Fable:66:100:%\n"
             "Codex wk:15:100:%\nAgy 3p:100:100:%\n"),
            (["ble", "lines", "-", "--now", "2026-11-28T12:09:53Z", "--limit", "12"],
             "Claude wk:62:100:%\nClaude wk Fable:66:100:%\nCodex wk:15:100:%\n"),
        ]
        for argv, expected in cases:
            with self.subTest(argv=argv):
                args = parser.parse_args(argv)
                out = io.StringIO()
                args.runner, args.stdin, args.out = None, io.StringIO(text), out
                with mock.patch.object(ble, "_now", side_effect=AssertionError("clock read")), \
                        mock.patch.object(sys, "stdin", io.StringIO("not json")), \
                        contextlib.redirect_stdout(io.StringIO()) as stray:
                    self.assertEqual(args.func(args), 0)
                self.assertEqual(out.getvalue(), expected)
                self.assertEqual(stray.getvalue(), "")

    def test_bad_now_rejected(self):
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            ble.main(["lines", "-", "--now", "2026-11-28 08:00"])

    def test_register_into_foreign_parser(self):
        import argparse
        parser = argparse.ArgumentParser()
        ble.register(parser.add_subparsers(dest="command"))
        args = parser.parse_args(["ble", "send", "--address", "AA:BB", "--source", "x.json"])
        self.assertEqual((args.address, args.source, args.limit), ("AA:BB", ["x.json"], 6))
        self.assertTrue(callable(args.func))


if __name__ == "__main__":
    unittest.main()

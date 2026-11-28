"""Packaging: the launcher, the plain systemd units, pyproject, the HM module.

Nothing here installs, enables or starts anything. The units are parsed, not
loaded; the one behaviour test (ExecStopPost) runs the unit's shell line with
the specifiers substituted by hand, against a temporary directory. The Home
Manager module is checked as text, since Nix evaluation is not available in
unittest.
"""
import configparser
import contextlib
import io
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest

DESKTOP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LAUNCHER = os.path.join(DESKTOP, "bin", "quotawatch")
SYSTEMD = os.path.join(DESKTOP, "systemd")
FIXTURE = os.path.join(DESKTOP, "tests", "fixtures", "snapshot-host-a.json")
NOW = "2026-11-28T08:00:00Z"
UNITS = ("quotawatch-bar.service", "quotawatch-bar.timer",
         "quotawatch-ble.service", "quotawatch-ble.timer")


def clean_env(**extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON") and k != "QUOTAWATCH_SOURCES"}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.update(extra)
    return env


def expected_bar_line():
    from quotawatch import cli
    out = io.StringIO()
    assert cli.main(["bar", "--source", FIXTURE, "--now", NOW], out=out) == 0
    return out.getvalue().strip()


def load_unit(name):
    """(configparser view, {(section, key): [every value]}) of a unit file."""
    path = os.path.join(SYSTEMD, name)
    cp = configparser.ConfigParser(strict=False, interpolation=None, delimiters=("=",))
    cp.optionxform = str
    with open(path, encoding="utf-8") as f:
        text = f.read()
    cp.read_string(text, source=path)
    every, section = {}, None
    for line in text.splitlines():
        line = line.strip()
        if not line or line[0] in "#;":
            continue
        if line.startswith("["):
            section = line.strip("[]")
            continue
        key, _, value = line.partition("=")
        every.setdefault((section, key.strip()), []).append(value.strip())
    return cp, every


def seconds(value):
    m = re.fullmatch(r"(\d+)(s?)", value)
    if not m:
        raise AssertionError(f"not a plain seconds value: {value!r}")
    return int(m.group(1))


class LauncherTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.link = os.path.join(self.tmp, "bin", "quotawatch")
        os.makedirs(os.path.dirname(self.link))
        os.symlink(LAUNCHER, self.link)

    def run_link(self, argv0, env):
        return subprocess.run(argv0 + [self.link, "bar", "--source", FIXTURE, "--now", NOW],
                              cwd=self.tmp, env=env, capture_output=True, text=True, timeout=60)

    def test_through_a_symlink_runs_the_checkout(self):
        # A decoy package earlier on PYTHONPATH: the launcher must put the
        # checkout's desktop/ ahead of it.
        decoy = os.path.join(self.tmp, "decoy", "quotawatch")
        os.makedirs(decoy)
        with open(os.path.join(decoy, "__init__.py"), "w") as f:
            f.write("raise SystemExit('decoy quotawatch imported')\n")
        p = self.run_link([sys.executable], clean_env(PYTHONPATH=os.path.dirname(decoy)))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout.strip(), expected_bar_line())

    def test_symlink_to_a_symlink(self):
        second = os.path.join(self.tmp, "again")
        os.symlink(self.link, second)
        p = subprocess.run([sys.executable, second, "--help"], cwd=self.tmp, env=clean_env(),
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("usage: quotawatch", p.stdout)

    def test_shebang_and_mode(self):
        with open(LAUNCHER, encoding="utf-8") as f:
            self.assertEqual(f.readline().rstrip("\n"), "#!/usr/bin/env python3")
        self.assertTrue(os.access(LAUNCHER, os.X_OK), "launcher is not executable")

    @unittest.skipUnless(os.path.exists("/usr/bin/env") and shutil.which("python3"),
                         "no /usr/bin/env or python3 (e.g. the Nix build sandbox)")
    def test_executed_directly(self):
        p = self.run_link([], clean_env())
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout.strip(), expected_bar_line())


class UnitFilesTest(unittest.TestCase):
    def test_all_present_and_parse(self):
        self.assertEqual(sorted(n for n in os.listdir(SYSTEMD) if not n.startswith(".")), sorted(UNITS))
        for name in UNITS:
            cp, _ = load_unit(name)
            self.assertIn("Unit", cp, name)
            self.assertTrue(cp["Unit"].get("Description"), name)

    def check_service(self, name, timeout_start):
        cp, every = load_unit(name)
        s = cp["Service"]
        self.assertEqual(s["Type"], "oneshot")
        self.assertEqual(seconds(s["TimeoutStartSec"]), timeout_start)
        self.assertEqual(s["EnvironmentFile"], "-%h/.config/quotawatch/env")
        self.assertIn("%h/.bin/quotawatch", s["ExecStart"])
        path = [v for v in every[("Service", "Environment")] if v.startswith("PATH=")]
        self.assertEqual(len(path), 1)
        self.assertIn("%h/.bin", path[0].split("=", 1)[1].split(":"))
        # A service is started only through its timer: no [Install] of its own.
        self.assertNotIn("Install", cp, name)
        # EnvironmentFile must come after Environment= for the file to override it.
        with open(os.path.join(SYSTEMD, name), encoding="utf-8") as f:
            lines = [l.split("=", 1)[0] for l in f.read().splitlines()]
        self.assertGreater(lines.index("EnvironmentFile"),
                           max(i for i, k in enumerate(lines) if k == "Environment"))
        return s

    def test_bar_service(self):
        s = self.check_service("quotawatch-bar.service", 45)
        start = s["ExecStart"].split()
        self.assertEqual(start[:4], ["%h/.bin/quotawatch", "bar", "--write", "%t/quotawatch/i3status"])
        # The source timeout must leave room inside TimeoutStartSec.
        source_timeout = float(start[start.index("--timeout") + 1])
        self.assertLess(source_timeout * 2, 45)
        self.assertIn("SERVICE_RESULT", s["ExecStopPost"])
        self.assertIn("%t/quotawatch/i3status", s["ExecStopPost"])

    def test_bar_stop_post_writes_the_fallback_unless_success(self):
        _, every = load_unit("quotawatch-bar.service")
        (line,) = every[("Service", "ExecStopPost")]
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        home = os.path.join(tmp, "home")
        os.makedirs(os.path.join(home, ".bin"))
        # A shim instead of a symlink to the launcher: its #!/usr/bin/env
        # shebang does not resolve in the Nix build sandbox.
        shim = os.path.join(home, ".bin", "quotawatch")
        with open(shim, "w", encoding="utf-8") as f:
            f.write(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(LAUNCHER)} "$@"\n')
        os.chmod(shim, 0o755)
        runtime = os.path.join(tmp, "run")
        # Hand-substituted specifiers: %h home, %t runtime dir, $$ a literal $.
        argv = re.findall(r"'[^']*'|\S+", line.replace("%h", home).replace("%t", runtime).replace("$$", "$"))
        argv = [a[1:-1] if a.startswith("'") else a for a in argv]
        self.assertEqual(argv[:2], ["/bin/sh", "-c"])
        target = os.path.join(runtime, "quotawatch", "i3status")
        for result, want in (("success", None), ("timeout", "quota ? ~"), ("signal", "quota ? ~")):
            with contextlib.suppress(FileNotFoundError):
                os.unlink(target)
            p = subprocess.run(["sh", "-c", argv[2]], env=clean_env(SERVICE_RESULT=result),
                               stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
            self.assertEqual(p.returncode, 0, p.stderr)
            if want is None:
                self.assertFalse(os.path.exists(target), result)
            else:
                with open(target, encoding="utf-8") as f:
                    # the fallback line ends with the local time it was written
                    self.assertRegex(f.read(), r"\A" + re.escape(want) + r" (Mon|Tue|Wed|Thu|Fri|Sat|Sun) \d\d:\d\d\Z", result)

    def test_ble_service(self):
        s = self.check_service("quotawatch-ble.service", 60)
        self.assertIn("%h/.bin/quotawatch ble send --timeout 20", s["ExecStart"])
        # Sources come from QUOTAWATCH_SOURCES (environment file), not a pipe.
        self.assertNotIn("|", s["ExecStart"])
        self.assertNotIn("--source", s["ExecStart"])
        self.assertNotIn("token-usage", s["ExecStart"])
        _, every = load_unit("quotawatch-ble.service")
        self.assertFalse([v for v in every[("Service", "Environment")] if "SNAPSHOT_CMD" in v])

    def test_timers(self):
        for name, period in (("quotawatch-bar.timer", 60), ("quotawatch-ble.timer", 300)):
            cp, _ = load_unit(name)
            t = cp["Timer"]
            self.assertEqual(t["Unit"], name.replace(".timer", ".service"))
            self.assertEqual(seconds(t["OnUnitActiveSec"]), period)
            self.assertLess(seconds(t["OnStartupSec"]), period)
            self.assertLess(seconds(t["AccuracySec"]), period)
            self.assertNotIn("Persistent", t)  # only meaningful for OnCalendar
            # Enabling is the user's act; the file only says where it would hook in.
            self.assertEqual(cp["Install"]["WantedBy"], "timers.target")


class PyprojectTest(unittest.TestCase):
    def setUp(self):
        with open(os.path.join(DESKTOP, "pyproject.toml"), "rb") as f:
            self.meta = tomllib.load(f)

    def test_metadata(self):
        p = self.meta["project"]
        self.assertEqual(p["name"], "quotawatch")
        self.assertEqual(p["version"], "0.1.0")
        self.assertEqual(p["requires-python"], ">=3.11")
        self.assertEqual(p["dependencies"], [])
        self.assertEqual(p["optional-dependencies"], {"ble": ["bleak"], "scrape": ["PyGObject"]})
        self.assertEqual(p["license"], "MIT")
        self.assertEqual(self.meta["tool"]["setuptools"]["packages"], ["quotawatch"])

    def test_script_target_is_callable(self):
        target = self.meta["project"]["scripts"]["quotawatch"]
        module, _, attr = target.partition(":")
        fn = getattr(__import__(module, fromlist=[attr]), attr)
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as e:
            fn(["--help"])
        self.assertEqual(e.exception.code, 0)
        self.assertIn("usage: quotawatch", out.getvalue())


class HomeManagerModuleTest(unittest.TestCase):
    def setUp(self):
        with open(os.path.join(DESKTOP, "nix", "home-manager.nix"), encoding="utf-8") as f:
            self.text = f.read()

    def test_every_enable_defaults_to_false(self):
        blocks = re.findall(r"\benable = mkOption \{(.*?)\n\s*\};", self.text, re.S)
        self.assertEqual(len(blocks), 3)  # enable, bar.enable, ble.enable
        for block in blocks:
            self.assertRegex(block, r"\bdefault = false;")
        self.assertNotIn("mkEnableOption", self.text)
        self.assertNotRegex(self.text, r"default = true;")

    def test_units_are_gated_on_enable(self):
        self.assertIn("mkIf (cfg.enable && cfg.bar.enable)", self.text)
        self.assertIn("mkIf (cfg.enable && cfg.ble.enable)", self.text)
        # No i3status configuration option, and no writing to its config.
        self.assertNotRegex(self.text, r"programs\.i3status|i3status\s*=|xdg\.configFile")

    def test_documented_options(self):
        for opt in ("package", "sources", "interval", "address"):
            m = re.search(r"\b%s = mkOption \{(.*?)\n\s*\};" % opt, self.text, re.S)
            self.assertIsNotNone(m, opt)
            self.assertIn("description", m.group(1), opt)

    def test_ble_unit_uses_sources(self):
        self.assertNotIn("snapshotCommand", self.text)
        self.assertNotIn("token-usage snapshot", self.text)
        self.assertIn("exec ${exe} ble send --timeout 20", self.text)
        self.assertEqual(self.text.count("sourcesEnv\n"), 2)  # bar and ble services

    def test_package_defaults(self):
        with open(os.path.join(DESKTOP, "nix", "package.nix"), encoding="utf-8") as f:
            text = f.read()
        self.assertIn("withBle ? false", text)
        self.assertIn("withScrape ? false", text)


if __name__ == "__main__":
    unittest.main()

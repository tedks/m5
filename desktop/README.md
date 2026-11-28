# quotawatch (desktop)

Linux frontends of the quota service described in
[`docs/specs/quota-service.md`](../docs/specs/quota-service.md). quotawatch
holds no numbers of its own: it reads `quota-snapshot/1` documents from one or
more hosts (`token-usage snapshot`), merges them, and renders them. It never
sees message content; the snapshot carries none.

Python 3.11+, standard library only. Run it from this directory, or put this
directory on `PYTHONPATH`:

```sh
cd desktop
python3 -m quotawatch bar                 # one line for the i3 bar
python3 -m quotawatch bar --write         # ... written to $XDG_RUNTIME_DIR/quotawatch/i3status
python3 -m quotawatch board               # the budget view (meters, projects, seats)
python3 -m quotawatch board --watch 30    # redraw every 30 s, e.g. in a tmux pane
python3 -m quotawatch snapshot            # the merged view as JSON
```

## Install

Every route is opt-in: this repository installs, enables and starts
nothing, and a host that does none of the below is unaffected by it.

**1. Symlink launcher and plain systemd units** (no build, no Home Manager):

```sh
ln -s ~/Projects/m5/master/desktop/bin/quotawatch ~/.bin/quotawatch
~/.bin/quotawatch bar                       # runs the checkout's copy, no install step

# optional: timers (the units expect the launcher at ~/.bin/quotawatch)
mkdir -p ~/.config/systemd/user ~/.config/quotawatch
ln -s ~/Projects/m5/master/desktop/systemd/quotawatch-bar.{service,timer} ~/.config/systemd/user/
echo 'QUOTAWATCH_SOURCES=ssh:framework0' > ~/.config/quotawatch/env   # optional; default local
systemctl --user daemon-reload
systemctl --user enable --now quotawatch-bar.timer
```

`bin/quotawatch` resolves its own path through symlinks and puts this
directory first on `sys.path`, so it needs only `python3` (3.11+) on PATH.
`~/.config/quotawatch/env` is optional; it is read by both services and may
also override their `PATH` (set in the units to `~/.bin`, `~/.local/bin`,
the Nix profiles and the usual system directories, because the user
manager's default PATH has none of the first ones and `local` needs
`token-usage`). The unit files' comments explain the timeouts: a hung
source cannot leave a stale line (a killed run rewrites the file as
`quota ? ~` and the time), a tick during a run joins it instead of starting another,
and there is no wait for the network at login (unreachable hosts show as
`~` until the next tick). The units assume `$HOME` has no spaces.

The BLE pair (`quotawatch-ble.{service,timer}`, every 5 minutes) needs the
`quotawatch.ble` module and `bleak` for that python3. It runs
`quotawatch ble send --timeout 20`, plus `--address $QUOTAWATCH_BLE_ADDRESS`
when that is set, and reads the same `QUOTAWATCH_SOURCES` as the bar (Home
Manager: `sources`), so it can send another host's meters, or several hosts
merged (per meter the newest reading). A failing source is logged and the
lines come from the rest; if every source fails nothing is sent and the run
fails. Of `--timeout` (at least 6.6 s), 5 s are kept for the scan, connect
and write and 0.6 s for the loader's grace, and the sources load in the
rest: with the unit's 20 s, a source slower than 14.4 s is dropped and the
others are still sent.

**2. Nix**, without installing anything:

```sh
nix run github:tedks/m5#quotawatch -- bar
nix build github:tedks/m5#quotawatch      # ./result/bin/quotawatch
```

The package is standard library only and runs the tests below in its check
phase. `quotawatch.override { withBle = true; }` adds bleak;
`withScrape = true` adds PyGObject, WebKitGTK 4.1 and the GTK wrapper
environment for the scraper. The build source is `desktop/` plus
`companion/app/src/test/resources/fixtures/` (the scraper tests read the
Android fixtures).

**3. Home Manager module** (`homeManagerModules.quotawatch`, also
`.default`; options under `programs.quotawatch`, every `enable` false by
default):

```nix
# flake inputs: m5.url = "github:tedks/m5";
{ inputs, ... }: {
  imports = [ inputs.m5.homeManagerModules.quotawatch ];
  programs.quotawatch = {
    enable = true;                  # alone: installs the package, nothing else
    sources = [ "ssh:framework0" ]; # default [ "local" ]
    bar.enable = true;              # user service + timer: bar --write every bar.interval (60) s
    # ble.enable = true;            # user service + timer: ble send every ble.interval (300) s
    # ble.address = "AA:BB:CC:DD:EE:FF";   # default null: scan
  };
}
```

The units match the plain ones above (Nix store paths instead of `~/.bin`,
`QUOTAWATCH_SOURCES` from `sources`). The default `package` is built with
your `pkgs` and includes bleak exactly when `ble.enable` is set. There is no
i3status option; add the `read_file` block below to your i3status config
yourself. The module was evaluated against Home Manager 26.05 with
everything off, with `enable` alone and with each timer on; it has not been
activated on a real host.

## Sources

Each command takes repeatable `--source SPEC`; without it,
`$QUOTAWATCH_SOURCES` (comma separated); without that, `local`.

| spec | what it does |
|---|---|
| `local` | runs `token-usage snapshot --panes` on this host |
| `ssh:HOST` | runs the same on HOST via `ssh -o BatchMode=yes -o ConnectTimeout=N -- HOST ...` |
| `ssh:HOST?no-scan` | ... with `--no-scan` (read the store without rescanning transcripts) |
| `unix:PATH` | `GET /v1/snapshot` from `token-usage serve --socket PATH` |
| `file:PATH` or `PATH` | a saved snapshot |
| `-` | a snapshot on standard input |

Sources are fetched concurrently, at most 8 at a time (and at most 64 in
all), under one `--timeout` deadline (default 20 s). Each source's document
is capped at 8 MiB, and a command source is killed as soon as its output
passes that. A file or stdin source that blocks (a hung network mount, a
pipe nobody writes to) cannot be interrupted, but quotawatch stops waiting
for it at the deadline and reports it as timed out, so the command still
finishes on time.
A failing source does not hide the others: the bar marks it with `~` and the
board names it with its reason.

**Pointing it at a remote agent host.** The desk usually has no transcripts;
the agents run elsewhere. With key-based ssh that needs no prompt:

```sh
export QUOTAWATCH_SOURCES=ssh:framework0            # or ssh:hostA,ssh:hostB
python3 -m quotawatch board
```

HOST must be a plain host name or ssh config alias (letters, digits, `.`, `-`;
not starting with `-`). For another user or port, add a `Host` entry to
`~/.ssh/config`. `token-usage` must be on PATH in the remote command's
environment.

Several hosts merge as the spec's "Several hosts" rule says. Per meter id the
reading with the newest `observed_at` wins (meters are account-wide). Ties
go, in order, to a reading whose window is still open over an expired one,
the higher percent, the later reset, and the host whose name sorts first, so
the order of `--source` never matters. A reading observed more than 300 s
ahead of this machine's clock is not used: the board names it under its host
and the bar shows that provider as `?`, so one skewed clock cannot hide the
others. When the winning reading has no measured burn, BURN/h comes from the
freshest other reading of the same window that has one and is not stale, and
the board says `burn from HOST`. All of this is decided again each time the
view is drawn, so a reading that expired or went stale since the sources
were read is treated as such. Seats and projects are listed per host, and a
seat's SHARE is of that provider's tokens on its own host, not of the merged
total.

## The i3status segment

i3status 2.14 has a `read_file` module. Add to the i3status config:

```
order += "read_file quota"

read_file quota {
        path = "/run/user/1000/quotawatch/i3status"
        format = "%content"
        format_bad = "quota -"
}
```

`1000` is the uid: the path is `$XDG_RUNTIME_DIR/quotawatch/i3status`, and
i3status does not expand variables, so write your own uid there (`id -u`).

What was verified against `man i3status` on the dev host (i3status
2.14-non-git): the module is `read_file` with options `path`, `format`
(placeholders `%title`, `%content`), `format_bad` (placeholders `%title`,
`%errno`, `%error`) and `Max_characters` (default: the first 254 characters,
never beyond 4095). The man page says a missing file prints "no file" and an
unreadable one "error read"; that `format_bad` replaces those messages is
from the man page's example, not from running i3status. Nothing here was run
under a live i3status.

Then keep the file fresh: the `quotawatch-bar` timer (see "Install") runs
`bar --write` every minute, or, from a shell started with the session:

```sh
while :; do ~/.bin/quotawatch bar --write; sleep 60; done
```

`bar --write` replaces the file atomically (mode 0600; a missing
`quotawatch/` directory is created mode 0700) and always leaves a line, even
when every source fails (`quota ? ~ Sat 14:05`), exiting 0 so a timer does not
flap.

Reading the segment, e.g. `C 5h 91% 2h00m · X wk 15% 5d18h · G 3p 100% 3d13h !2 ~ Sat 14:05`:

- one entry per provider: C Anthropic, X OpenAI, G Google (GitHub is not
  shown); the tightest window that is neither expired nor older than 6 hours,
  its used percent (rounded half up, like the M5's BLE lines) and the time
  to its reset. A per-model limit appears only when it is tighter than the
  account-wide ones.
- `?` instead of a reading: no host has a fresh (not expired, not stale)
  account-wide reading for that provider, because its readings are expired
  or stale, a host reports its reader failed (`meters.anthropic` in its
  errors), or a reading was dropped as too far ahead of this machine's
  clock. A per-model limit never stands in for a missing account-wide one.
  If one host fails but another reports the provider freshly, that reading
  is shown (meters are account-wide) and `~` marks the failure.
- `!N`: N open tripwire incidents.
- `~`: a host's last completed scan (`store.age_seconds`) is more than 20
  minutes old or it has never been scanned, a source failed, or a host
  reported an error in a part the bar shows (`store`, `meters` or
  `meters.<provider>`, `incidents`). Routine notes do not set it: no
  calibration history yet (`meters.burn`), pane lookup (`seats.panes`),
  seats, projects or the posture; the board lists those. An idle host whose
  scan timer runs reads as fresh.
- `Sat 14:05`, always last: the local weekday and time the line was
  written (English weekday names, whatever the locale). The file is
  rewritten every minute by the timer, so a marker that is not now (give or
  take a minute) means the writer has stopped: the timer was stopped or
  removed, the user manager is gone, or every run is being killed before it
  writes. Nothing else about the line can be trusted then. The one blind
  spot is a writer dead for exactly a whole week. `bar --no-clock` leaves
  the marker out (then nothing shows a stopped writer).

At most 64 characters. To fit, durations go first, then whole providers
from the right (Google, then OpenAI, then Anthropic, shown as one `…`), then
the incident count; the `~` and the time are never dropped and no entry is
cut in the middle. People who wrap i3status's output can use
`quotawatch.bar.i3bar_block`, which adds `short_text` (no durations, the
same rule) and a colour (yellow from 75%, red from 90% of the tightest shown
meter).

## The board

`board` renders the spec's budget view: a header per host (time since the
last completed scan, or "never scanned"; the posture's provider, reason and
gated providers, nothing else), the meter table (USED, LEFT/h = percent
that can be spent per hour and still reach the reset, BURN/h = measured,
RESETS, SEEN = age of the reading, and flags), then projects with their
seats (pane, model, turns/h, cached tokens/h, average context, share, open
tripwire conditions, `(idle)` for seats without a turn in 10 minutes), then
incidents not already shown on a seat. A part the snapshot names in
`errors` is shown as `PART unavailable: reason` in its own section
(`meters.*` under the meter table, `seats*` under the projects, `incidents`
under INCIDENTS, `posture` in the header), so an empty section is never
mistaken for "nothing to report". Colour only on a terminal, and not
when `NO_COLOR` is set.

Under each host header a line gives, per provider, live seats / seats and
cached tokens per hour on that host. LEFT/h is the contract's allowance,
which never spreads the percent left over less than 5% of the window; when
that floor is in effect (the last 8.4 h of a weekly window) the value gets a
`*` and a footnote gives the plain division, e.g.
`* allowance floored: 43% left over 7.1h (6.1/h), Claude wk`.

A busy host has far more seats than a glance can take, so the board is
limited by default: the top 12 projects by cached tokens (`--projects N`)
and, per project, its top 3 seats (`--seats N`), each followed by
`… N more seats (M live)` or `… N more projects`. Sub-agent seats
(`parent/agent`) are indented under their parent, labelled by the agent
part, and limited the same way per parent. A seat with an open incident,
its parent, and its project are never hidden. `--project NAME`
(repeatable) shows only those projects, with all their seats and only
their incidents. `0` means no limit.

## Exit codes

`snapshot` and `board` exit 1 when every source failed (after printing what
they have); `bar` exits 0 then. `bar --write` without `XDG_RUNTIME_DIR` set
exits 2.

## Tests

```sh
cd desktop && python3 -m unittest discover -s tests -v
```

`tests/test_packaging.py` covers the launcher (through a symlink), the unit
files (parsed, plus the bar's `ExecStopPost` line run against a temporary
directory), `pyproject.toml` and the Home Manager module's defaults (as
text; Nix is not needed to run the tests).

No network, ssh or provider calls: commands go through an injected runner,
and the Unix socket test serves a fixture from an in-test HTTP server.
`quotawatch/contract.py` is the executable contract; do not edit it in place.

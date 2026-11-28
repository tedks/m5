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

Sources are fetched concurrently, each bounded by `--timeout` (default 20 s).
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
reading with the newest `observed_at` wins (meters are account-wide); on a tie
the higher percent wins. A reading observed more than 300 s ahead of this
machine's clock is not used, and the board names it under its host, so one
skewed clock cannot hide the others. When the winning reading has no measured
burn, BURN/h comes from another host's reading of the same window, and the
board says `burn from HOST`. Seats and projects are listed per host, and a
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

Then keep the file fresh, e.g. from a shell started with the session:

```sh
while :; do (cd ~/Projects/m5/master/desktop && python3 -m quotawatch bar --write); sleep 60; done
```

or a systemd user timer that runs `python3 -m quotawatch bar --write` every
minute. Nothing is installed by this repository.

`bar --write` replaces the file atomically (mode 0600; a missing
`quotawatch/` directory is created mode 0700) and always leaves a line, even
when every source fails (`quota ? ~`), exiting 0 so a timer does not flap. The
`~` marker is computed when the line is written, so a writer that stops
running leaves its last line in place unmarked: watch the timer itself.

Reading the segment, e.g. `C 5h 91% 2h00m · X wk 15% 5d18h · G 3p 100% 3d13h !2 ~`:

- one entry per provider: C Anthropic, X OpenAI, G Google (GitHub is not
  shown); the tightest window that is neither expired nor older than 6 hours,
  its used percent (rounded half up, like the M5's BLE lines) and the time
  to its reset. A per-model limit appears only
  when it is tighter than the account-wide ones.
- `?` instead of a reading: every meter of that provider is expired or stale.
- `!N`: N open tripwire incidents.
- `~`: a host's last completed scan (`store.age_seconds`) is more than 20
  minutes old or it has never been scanned, or a source failed. An idle host
  whose scan timer runs reads as fresh.

At most 60 characters (durations are dropped first). People who wrap
i3status's output can use `quotawatch.bar.i3bar_block`, which adds
`short_text` and a colour (yellow from 75%, red from 90% of the tightest
shown meter).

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

## Exit codes

`snapshot` and `board` exit 1 when every source failed (after printing what
they have); `bar` exits 0 then. `bar --write` without `XDG_RUNTIME_DIR` set
exits 2.

## Tests

```sh
cd desktop && python3 -m unittest discover -s tests -v
```

No network, ssh or provider calls: commands go through an injected runner,
and the Unix socket test serves a fixture from an in-test HTTP server.
`quotawatch/contract.py` is the executable contract; do not edit it in place.

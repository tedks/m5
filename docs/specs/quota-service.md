# Quota service and its frontends

Status: draft spec, 2026-11-28. Tracer PRs accompany it; nothing here is
enabled on any host.

## Intent

One local service owns the quota picture for a machine that runs coding agents
(Claude Code, Codex, Antigravity `agy`). Everything that shows quota is a
frontend of that service and holds no numbers of its own:

```
 native readers                      scrapers (optional)
 Codex rollouts ─┐                   Linux logged-in page fetch ─┐
 Claude transcripts + statusline ─┤                              │ quota-observation/1
 agy cli.log (exhaustion only) ───┤                              ▼
                                  ▼                       ┌──────────────┐
                           ┌────────────────────────────►│ quota service │  counts-only store
                           │  scan                        │ (token-usage) │  ~/.local/state/token-usage
                           │                              └──────┬───────┘
                           │                                     │ quota-snapshot/1
              ┌────────────┴───────┬───────────────┬─────────────┼──────────────┐
              ▼                    ▼               ▼             ▼              ▼
      i3status segment      terminal board     M5 over BLE   orgs `usage`   tripwire
      (Linux desktop)       (CTO, any tmux)    (Linux host)   skill          (unchanged)

 Android app: unchanged. It scrapes and drives the M5 on its own.
```

Two contracts, both small JSON documents:

- **`quota-snapshot/1`**, outbound. The only thing a frontend reads.
- **`quota-observation/1`**, inbound. The only way a scraper adds a meter.

Token counts have one source: the service's own scan of harness transcripts
(`token_usage.py`). Scrapers contribute quota meters only, never counts.

## Assumptions

- The agents and the desk are often different machines. The agent host has no
  bar; the workstation has no transcripts. A frontend must be able to read a
  service on another host, and the fleet already has key-based ssh.
- Meters are account-wide; counts are per host. A frontend merging two hosts
  takes the freshest reading per meter id and concatenates seats.
- Provider meters move in whole percents and are observed only when a harness
  reports them. A reading has an age and can expire (its reset time passed
  with no newer reading). Frontends show both rather than a confident number.
- A session's share of the meter cannot be attributed: the service's own
  calibration withholds token weights until they are defensible. The board
  therefore ranks seats by measured tokens and turns, and shows quota left per
  meter, not "percent of quota burned by lane X".
- Nothing in either contract carries message, prompt, tool or reasoning
  content. A seat carries a session id, model, project name and worktree
  directory name; not the full working directory.

## The service

Lives in the token-usage code (`scripts/usage` in the dotfiles repo today; see
"Where the code lives"). It has three faces over one locked store:

| face | command | use |
|---|---|---|
| read | `token-usage snapshot [--window M] [--panes] [--no-scan]` | prints `quota-snapshot/1` |
| write | `token-usage observe < observation.json` | validates and stores `quota-observation/1` |
| daemon | `token-usage serve --socket PATH [--scan-every S]` | the same two over a Unix socket: `GET /v1/snapshot`, `POST /v1/observations`; rescans on a timer |

The daemon is a convenience, not a second implementation: the handlers call
the same functions as the commands, and the store lock is the only
coordination with the tripwire tick. A remote frontend needs no listening
port: `ssh HOST token-usage snapshot` is the remote transport. The socket is
mode 0600 in `$XDG_RUNTIME_DIR`; there is no TCP listener.

Why not D-Bus or HTTP on localhost: D-Bus does not cross hosts and adds a
binding for one method; a TCP port needs authentication that ssh and file
permissions already provide.

### Native readers

| source | meters | counts |
|---|---|---|
| Codex rollouts (`token_count.rate_limits`) | `openai`, `openai.secondary` | yes |
| Claude transcripts; statusline `rate_limits` | `anthropic.five_hour`, `anthropic.seven_day` | yes |
| agy `cli.log` 429 "quota reached … Resets in NhNmNs" | `google.third_party` at 100% until the stated reset | no (agy records no token counts the service can read) |

The agy reader matches one fixed error pattern and keeps only its timestamp
and reset duration. It can say "exhausted until T"; it cannot say "40% used".

### Scrapers

The Android app's approach, on Linux: a logged-in browser profile fetches the
page's own usage JSON (`claude.ai/api/organizations/<org>/usage`,
`chatgpt.com/backend-api/wham/usage`), and a pure function turns that body
into a `quota-observation/1`. This adds what the native readers lack: a
reading when no harness is running, and Claude's per-model weekly limits.
The parser is in the tracer and tested on the recorded bodies the Android
tests already use. The login window and scheduled fetch are not built; see
"Gaps".

## Contract: `quota-snapshot/1`

One JSON object. Times are ISO-8601 UTC with `Z`. A consumer must reject a
`schema` whose name or major version it does not know, and must ignore keys
it does not know.

```
{
  "schema": "quota-snapshot/1",
  "generated_at": TIME,
  "host": "short hostname of the service",
  "window_minutes": 60,                  // the trailing window seats are measured over
  "store": {"scanned": bool,             // false with --no-scan
            "age_seconds": int|null},    // since the last completed scan; see below
  "meters": [Meter],                     // sorted by id
  "posture": Posture|null,               // token-usage posture, verbatim; null when unavailable
  "seats": [Seat],                       // sorted by cached tokens, largest first
  "projects": [Project],                 // same order
  "incidents": [Incident],               // every open one, and those recovered in the last 24 h
  "errors": {"<part>": "reason"}         // parts that could not be built; the rest is still valid
}
```

`store.age_seconds` is the time since the service last **completed a scan**
of its sources, whether or not that scan found new data: an idle host with a
running scan timer reads as fresh. `null` means the store has never been
scanned or its state cannot be read. Storing an observation is not a scan and
does not reset it.

`errors` keys name the part that failed by its top-level key, optionally
followed by a detail: `posture`, `seats`, `incidents`, `store` (the scan
failed; the snapshot was read from the store as it stood), `meters.anthropic`
(a reader's source error), `meters.burn` (no calibration history),
`seats.panes` (pane lookup failed). A part named in `errors` without a detail
is empty or null because it failed, not because there was nothing to report.

**Exit status.** `token-usage snapshot` exits 0 and prints a valid object
whenever one can be built, with failed parts named in `errors`. It exits
nonzero only when it prints no valid object (unreadable config, unreadable
store directory), with the reason on stderr.

**No reader waits on a scan.** `snapshot --no-scan`, `posture --no-scan` and
the daemon's `GET /v1/snapshot` read the store without taking its lock (state
is replaced atomically; turn files are append-only), so a long scan, including
the daemon's timed rescan, cannot delay them. Only commands that scan or
store an observation take the lock.

**Meter**

| key | type | meaning |
|---|---|---|
| `id` | string | `provider.window[.scope…]`, lower-case `[a-z0-9_]` components. Known: `anthropic.five_hour`, `anthropic.seven_day`, `anthropic.seven_day.model.<name>`, `openai`, `openai.secondary`, `google.third_party` |
| `provider` | string | first component: `anthropic`, `openai`, `google`, `github` |
| `label` | string | at most 15 ASCII characters, `<provider name> <window>[ <scope>]`, e.g. `Claude 5h`, `Codex wk`, `Claude wk Fable` |
| `window_minutes` | int \| null | 300, 10080, or null when the source does not say |
| `used_percent` | number \| null | 0–100; null when `expired` |
| `resets_at` | TIME \| null | |
| `observed_at` | TIME | when the harness or scraper saw it, never the scan time |
| `age_seconds` | int | `generated_at − observed_at` |
| `expired` | bool | `resets_at` has passed with no newer reading |
| `seconds_to_reset` | int \| null | null when expired or unknown |
| `allowance_pct_per_hour` | number \| null | `(100 − used) / hours to reset`: what can be spent per hour and still reach the reset |
| `burn_pct_per_hour` | number \| null | measured rise between distinct readings of this window; null until an hour of readings exists |
| `exhausts_before_reset` | bool \| null | from `burn_pct_per_hour`; null when unknown |
| `source` | string | which reader or scraper |

A meter id with more than two components is **scoped**: it is narrower than
the account-wide window named by its first two components (a per-model weekly
limit, for example). `openai` and `openai.secondary` are the two Codex
windows, named as the store has always named them.

**Seat** — one agent session with turns in the window.

| key | type | meaning |
|---|---|---|
| `session` | string | session id; a Claude subagent is `parent/agent` |
| `provider`, `model` | string | |
| `project` | string | first directory under the projects root |
| `worktree` | string | last component of the working directory |
| `pane` | string \| null | tmux pane `%N` when known (`--panes`, or an incident recorded it) |
| `live` | bool | a turn in the last 10 minutes |
| `first`, `last` | TIME | first and last turn in the window |
| `turns_per_hour` | number | |
| `cached_per_hour`, `uncached_per_hour`, `output_per_hour` | int | tokens |
| `avg_context` | int | tokens re-read per turn |
| `cached_share` | number | 0–1, of this provider's cached tokens on this host in the window |
| `incidents` | [string] | open tripwire conditions: `turns`, `cached`, `context`, `broad` |

**Project** — seats summed by `project` and `provider`: `project`, `provider`,
`seats`, `live_seats`, `turns_per_hour`, `cached_per_hour`,
`uncached_per_hour`, `output_per_hour`, `cached_share`.

**Incident** — `key`, `condition`, `phase` (`breach` \| `recovered`), `since`,
`recovered` (TIME \| null; never null when `phase` is `recovered`), `session`,
`project`, `model`, `pane`, `detail`.

### Derived views (frontends compute these; they are not new data)

- **Bar segment**: per provider the tighter of its windows, as
  `C 5h 42% 2h10m · X wk 71% 3d`, coloured at 75/90%, `?` for expired or
  stale, `!N` for N open incidents.
- **BLE lines** for the M5 (`Name:used:limit:unit`, existing wire contract):
  one line per non-expired meter, `label:round(used_percent):100:%`, at most
  six, five-hour windows first.

## Contract: `quota-observation/1`

```
{
  "schema": "quota-observation/1",
  "source": "linux-scrape.claude",       // [a-z0-9._-]{1,64}; stored as the meter's source
  "observed_at": TIME,
  "meters": [{"id": METER_ID, "used_percent": 0–100,
              "window_minutes": int|null, "resets_at": TIME|null}]
}
```

The service rejects the whole document when: the schema is unknown; an id is
malformed or its provider unknown; a percentage is not a finite number in
0–100; `observed_at` is more than 5 minutes in the future or more than 24
hours old; a `resets_at` is not after `observed_at`; or a `window_minutes`
contradicts an id that defines its own window (`anthropic.five_hour` is 300,
`anthropic.seven_day` and its scoped meters 10080, `openai` 10080). For those
ids null is accepted and stored as the defined value, because the service's
provider-posture decision depends on these windows being what the id says. An accepted meter
replaces the stored one only if its `observed_at` is newer, the rule every
native reader already follows. Nothing but these fields is stored.

A scraped reading and a native reading of the same meter id are the same
account-wide fact from two observers; the newer wins and `source` says which.

## The budget view

`quotawatch board` renders one snapshot (or several hosts merged) for a CTO:

```
framework0 · store 2 min old · prefer openai (anthropic 5h gated)
METER        USED  LEFT/h  BURN/h  RESETS   SEEN
Claude 5h     91%    4.5     7.0   2h00m    3m   ! exhausts before reset
Claude wk     62%    0.4     0.3   4d02h    3m
Codex wk      15%    0.6      –    5d18h   41m
PROJECT/SEAT           PANE  MODEL        TURNS/h  CACHED/h  CTX   SHARE
webapp                                       410     71.2M          64%
  webapp-lane-a        %212  opus-5-5        310     58.0M   190k   52%  ! turns cached
  ...
```

It answers the two CTO questions directly: which lane is burning (seats
ranked by cached tokens, share of the provider's host total, open tripwire
conditions) and how much is left before a reset (per meter: percent left per
hour, measured burn, time to reset, and whether the burn outruns the reset).

## Desktop form

Ted's desk runs i3 with i3status (`output_format = "i3bar"`) on X11.

- **Primary: an i3status segment.** i3status 2.14 has `read_file`; the
  frontend writes one line to `$XDG_RUNTIME_DIR/quotawatch/i3status` and the
  bar shows it. No wrapper around `status_command`, no change to the bar's
  process tree, and a dead frontend leaves a stale line that its own age
  marker exposes.
- **Detail: the terminal board**, bound to a key or run in a tmux pane. The
  people who need the per-seat view (CTO agents and Ted) are already in tmux.
- **Not a windowed app, and not a tray icon yet.** i3bar's tray is XEmbed
  only; an AppIndicator needs a StatusNotifier host that this desktop does
  not run, so a tray icon means a legacy GTK3 status icon or an extra proxy
  for a popup that shows less than the board. Revisit if the bar segment
  proves too small.

## Where the code lives

| part | repo | why |
|---|---|---|
| service: readers, store, `snapshot`, `observe`, `serve`, tripwire | dotfiles `scripts/usage` | the store, tripwire and installers already live there and are in use; moving them is a migration, not a tracer |
| frontends: `quotawatch` (bar, board, BLE, scrape parser), Nix package, Home Manager module | m5 `desktop/` | QuotaWatch is the product name; the BLE wire contract and scraper fixtures are here |
| fleet install (opt-in) | dotfiles `scripts/install` | same pattern as `install-token-tripwire` |
| `usage` skill reading the snapshot | orgs | optional; the skill keeps working without it |

A public release needs the service in a public repo: see the product note.

## Gaps the tracer leaves open

- No login window or scheduled fetch for the Linux scraper; only the parser
  and the ingest path.
- BLE writing is implemented against the wire contract but not run against
  hardware (the M5 does not enumerate on the dev host).
- agy contributes exhaustion only.
- No tray icon.
- Multi-host merge is in the frontend and tested on fixtures, not on two
  live hosts.
- GitHub Actions minutes stay Android-only.

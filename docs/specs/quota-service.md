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

Why not D-Bus or a TCP listener: D-Bus does not cross hosts and adds a
binding for one method; a TCP port needs authentication that ssh and file
permissions already provide. The socket speaks HTTP/1.1 only because the
standard library has a server and a client for it.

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

One JSON object. Times are ISO-8601 UTC with `Z` and at most six fractional
digits; numbers have magnitude below 10^12. A consumer must reject any
`schema` other than exactly `quota-snapshot/1` and must ignore keys it does
not know. A producer must not
emit keys this section does not name: `validate_snapshot(strict=True)` is the
producer's boundary test.

```
{
  "schema": "quota-snapshot/1",
  "generated_at": TIME,
  "host": "short hostname of the service",
  "window_minutes": 60,                  // the trailing window seats are measured over
  "store": {"scanned": bool,             // false with --no-scan
            "age_seconds": int|null},    // since the last completed scan; see below
  "meters": [Meter],                     // sorted by id
  "posture": Posture|null,               // the provider-choice decision; null when unavailable
  "seats": [Seat],                       // order is not significant
  "projects": [Project],                 // order is not significant
  "incidents": [Incident],               // every open one, and those recovered in the last 24 h
  "errors": {"<part>": "reason"}         // parts that could not be built; the rest is still valid
}
```

`store.age_seconds` is the time since the service last **completed a scan**
of its sources, whether or not that scan found new data: an idle host with a
running scan timer reads as fresh. `null` means the store has never been
scanned or its state cannot be read. Storing an observation is not a scan and
does not reset it.

`errors` keys name the part that failed by its top-level key (`store`,
`meters`, `posture`, `seats`, `projects`, `incidents`), optionally followed by
a detail. For example: `store` (the scan failed; the snapshot was read from
the store as it stood), `meters.anthropic` (a reader's source error),
`meters.burn` (no calibration history), `seats.panes` (pane lookup failed). A
part named in `errors` without a detail
is empty or null because it failed, not because there was nothing to report.
A reason is one line of at most 200 characters from the producer's own
vocabulary, with no unbroken run longer than 48 characters. It never contains
a path: an exception message that names a file
is replaced, not forwarded, because a transcript path encodes a working
directory.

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
| `id` | string | `provider.window[.scope…]`: at least two lower-case `[a-z0-9_]` components, except the two Codex ids below. Known: `anthropic.five_hour`, `anthropic.seven_day`, `anthropic.seven_day.model.<name>`, `google.third_party`, and the legacy `openai` and `openai.secondary` |
| `provider` | string | first component: `anthropic`, `openai`, `google`, `github` |
| `label` | string | 1–15 printable ASCII characters with no `:`, `<provider name> <window>[ <scope>]`, e.g. `Claude 5h`, `Codex wk`, `Claude wk Fable`. The producer truncates a longer label to 15 |
| `window_minutes` | int \| null | the id's defined window where it has one (below), else what the source reported, else null |
| `used_percent` | number \| null | 0–100; null exactly when `expired` |
| `resets_at` | TIME \| null | |
| `observed_at` | TIME | when the harness or scraper saw it, never the scan time |
| `age_seconds` | int | `generated_at − observed_at`; can be slightly negative under clock skew, never below −300 |
| `expired` | bool | exactly `resets_at ≤ generated_at`. An expired meter carries its times and nothing else: every derived field below is null |
| `seconds_to_reset` | int \| null | `resets_at − generated_at`; null when expired or when `resets_at` is null |
| `allowance_pct_per_hour` | number \| null | `(100 − used) / hours to reset`: what can be spent per hour and still reach the reset. Hours to reset is never taken as less than 5% of the window (one minute when the window is unknown). Null exactly when expired or `resets_at` is null |
| `burn_pct_per_hour` | number \| null | measured rise between distinct readings of this window; null until an hour of readings exists |
| `exhausts_before_reset` | bool \| null | whether that burn reaches 100% before the reset, counted from the reading: `observed_at + (100 − used) / burn` hours is before `resets_at`. False when the burn is zero or negative; null exactly when there is no burn or no `resets_at` |
| `source` | string | which reader or scraper; at most 64 printable characters, no `/` |

A meter id with more than two components is **scoped**: it is narrower than
the account-wide window named by its first two components (a per-model weekly
limit, for example).

**Windows defined by the id.** `anthropic.five_hour` and everything scoped
beneath it is a 300-minute window; `anthropic.seven_day` and everything scoped
beneath it is 10080; `openai` is 10080. For these a snapshot always states
that `window_minutes`, and `resets_at` is no more than one window after
`observed_at`. `openai` and `openai.secondary` are the two Codex windows under
the names the store has always used: `openai` is the weekly one, and
`openai.secondary` is whatever other window Codex reports (never 10080: that
is `openai`), so a consumer reads its `window_minutes` rather than assuming
five hours. A reset is never more than 31 days after its observation, whatever
the window. A reader or scraper
assigns a Codex reading to one of the two by its window length, never by its
position in the provider's response; a reading that fits neither is dropped
and named in `errors`.

**Derived fields are checked, and recomputed by whoever renders later.** The
validator rejects a snapshot whose `age_seconds`, `expired`,
`seconds_to_reset`, `allowance_pct_per_hour` or `exhausts_before_reset`
disagree with its own timestamps, percent and burn (`contract.allowance` and
`contract.exhausts` are the formulas; producers call them too). Two
tolerances apply and are named constants in the contract: a stated allowance
may differ from the formula by 0.01 percent per hour or 1% of it, whichever
is larger; and when the projected crossing of 100% falls within 60 seconds of
the reset, either verdict is accepted. A frontend
that shows a snapshot any time after `generated_at` recomputes the first four
against its own clock. `exhausts_before_reset` does not depend on the clock.

**Stale.** A reading is stale when it is more than 6 hours old at the moment
it is shown (`STALE_SECONDS`), whether or not it has expired. A stale meter is
shown as unknown: `?` in the bar, flagged on the board, omitted from the BLE
lines. This is also what bounds a reading with no `resets_at`, which can never
expire.

**Posture** is the service's provider-choice decision, in the shape
`token-usage posture --json` has always had:

| key | type | meaning |
|---|---|---|
| `provider` | `openai` \| `anthropic` \| `none` | which provider to spend next; `none` when both are gated |
| `reason` | string | one line, no path |
| `gated` | {openai, anthropic: bool} | at its limit now |
| `scores` | {openai, anthropic: number \| null} | allowance rate, percent per hour; null when that provider's meter expired |
| `used_percent` | {openai, anthropic: number \| null} | weekly meters |
| `resets_at` | {openai, anthropic: TIME} | weekly resets |
| `stale` | {openai, anthropic: bool} | |
| `staleness` | {`stale`: bool, `newest_observed`: TIME, `age_seconds`: int, `expired`: {meter id: age in seconds}} | |

`provider` is never a gated provider, and is `none` exactly when both are
gated; the validator rejects a posture that says otherwise. A posture may
still rest on old evidence: when `staleness.stale` is true the choice is a
fallback (the sooner reset), not an estimate, and `reason` says so. A frontend
may show `provider`, `reason`, `gated` and that stale flag; the rest is
evidence.

**Seat** — one agent session with turns in the window.

| key | type | meaning |
|---|---|---|
| `session` | string | session id of at most 64 characters from `[A-Za-z0-9._:@-]`; a Claude subagent is `parent/agent`, each part bounded the same way |
| `provider`, `model` | string | `model` is 1 to 64 characters; see "Names the producer has to change" |
| `project` | string | first directory under the projects root; one path component, at most 64 characters |
| `worktree` | string | last component of the working directory, at most 64 characters; empty when the session has none. A seat whose session id does not fit is dropped and counted in `errors["seats.dropped"]` |
| `pane` | string \| null | tmux pane `%N` when known (`--panes`, or an incident recorded it) |
| `live` | bool | a turn in the last 10 minutes |
| `first`, `last` | TIME | first and last turn in the window |
| `turns_per_hour` | number | |
| `cached_per_hour`, `uncached_per_hour`, `output_per_hour` | int | tokens |
| `avg_context` | int | tokens re-read per turn |
| `cached_share` | number | 0–1, of this provider's cached tokens on this host in the window |
| `incidents` | [string] | open tripwire conditions, each at most once: `turns`, `cached`, `context`, `broad` |

**Names the producer has to change.** In a `project`, `worktree` or `model`
the producer replaces with `_` each `/`, `\`, `~`, code point U+0000 to
U+001F, U+007F, and each byte that is not valid UTF-8. If that changed the
name, or the result is longer than 64 characters, the label is the first 55
characters of the result, `~`, and the first 8 hexadecimal digits, in lower
case, of the SHA-256 of the original name. The hash input is the original
name's UTF-8 encoding (for a model, the decoded string the harness reported;
for a directory name that is not valid UTF-8, its bytes on disk). A name that
needed no change is emitted as it is. Because `~` is always replaced, it
appears in a label only before that hash, and the validator rejects any other
use: a generated label can never equal an unchanged name, and the same name
gets the same label on every host. Two names that differ only in a replaced
character, or only past a long shared prefix, get different labels unless
their 32-bit hash prefixes collide, which is unlikely and not impossible; a
consumer that needs certainty about project identity should not rely on
labels.

**Project** — seats summed by `project` and `provider`: `project`, `provider`,
`seats`, `live_seats`, `turns_per_hour`, `cached_per_hour`,
`uncached_per_hour`, `output_per_hour`, `cached_share`.

**Incident** — `key` (this incident's own `<session>|<condition>`; unique
within a snapshot), `condition`, `phase` (`breach` \| `recovered`), `since`,
`recovered` (TIME, set exactly when `phase` is `recovered`), `session`,
`project`, `model`, `pane` (`%N` \| null), `detail`. An incident always names
its session. `detail` is the tripwire's numeric summary in one fixed form per
condition, or null:

| condition | detail |
|---|---|
| `turns` | `turns/h 315>300` |
| `cached` | `cached/h 60.2M>60.0M` |
| `context` | `avg ctx 127.8k-387.5k>100.0k for 30m` (the range may be one value) |
| `broad` | `broad searches/60m 5>3` |

A number in any of these may carry `k`, `M` or `B`. The producer emits null
for anything else the tripwire recorded there. The
search root a `broad` incident names is a path and is never forwarded.

### Derived views (frontends compute these; they are not new data)

- **Bar segment**: per provider the tighter of its windows, as
  `C 5h 42% 2h10m · X wk 71% 3d`, coloured at 75/90%, `?` for expired or
  stale, `!N` for N open incidents.
- **BLE lines** for the M5 (`Name:used:limit:unit`, existing wire contract):
  one line per meter that is neither expired nor stale,
  `label:round(used_percent):100:%`, five-hour windows first. Six by default,
  which is one page of the firmware's display; the firmware keeps twelve.
- **Several hosts.** A frontend merging snapshots keeps, per meter id, the
  reading with the newest `observed_at`; on a tie a live reading beats an
  expired one, then the higher `used_percent`, then the later `resets_at`,
  then the host whose name sorts first by code point, so every frontend
  picks the same
  one. A reading observed more
  than 300 seconds ahead of the frontend's own clock is not eligible and is
  reported against its host, so one badly wrong clock cannot mask every other
  host. Inside that bound the merge trusts the hosts' clocks: two hosts whose
  clocks differ by a few minutes can have their readings ordered wrongly, and
  the cost is one whole-percent step taken minutes apart. Hosts are assumed to
  keep time by NTP; the merge does not try to do better than that.
  `burn_pct_per_hour` and `exhausts_before_reset` are
  measurements one host made over its own history: when the winning reading
  has none, the frontend takes the burn from the freshest other reading of the
  same window (same id and `resets_at`) that has one, skipping readings whose
  burn is null or that are stale, says which host it came from, and
  recomputes `exhausts_before_reset` with `contract.exhausts` from that burn
  and the winning reading's own percent and times.
  Seats, projects and incidents are concatenated with their host;
  `cached_share` stays relative to its own host.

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

The service rejects the whole document when: the schema is unknown; any key
is one this section does not name; an id is malformed or its provider
unknown; a percentage is not a finite number in 0–100; `observed_at` is more
than 5 minutes in the future or more than 24 hours old; a `resets_at` is not
after `observed_at`, or is more than one window after it; or a
`window_minutes` contradicts an id that defines its own window. For those ids
null is accepted and stored as the defined value, because the service's
provider-posture decision depends on these windows being what the id says.

The service stores an accepted reading with `observed_at` no later than its
own clock at receipt, so a scraper whose clock runs ahead cannot hold a meter
against newer native readings. An accepted meter replaces the stored one only
if its `observed_at` is newer, the rule every native reader already follows.
Nothing but these fields is stored.

**How the scraper learns the outcome.**

| transport | stored or ignored | rejected (do not retry unchanged) | busy (retry later) |
|---|---|---|---|
| `token-usage observe` | exit 0; stdout `{"accepted": [ids], "ignored": [ids]}` | exit 1; reason on stderr | exit 75 (`EX_TEMPFAIL`); reason on stderr |
| `POST /v1/observations` (HTTP/1.1 over the Unix socket, body at most 64 KB) | 200 with the same JSON | 400 `{"error": reason}`; 413 when too large | 503 `{"error": reason}` |

`ignored` ids had a stored reading at least as new; that is success.

A scraped reading and a native reading of the same meter id are the same
account-wide fact from two observers; the newer wins and `source` says which.

## The budget view

`quotawatch board` renders one snapshot (or several hosts merged) for a CTO:

```
agenthost · last scan 2m ago · prefer openai (Anthropic is gated; OpenAI remains available)
METER        USED  LEFT/h  BURN/h  RESETS   SEEN
Claude 5h     91%    4.5     7.0   2h00m    3m   ! exhausts before reset
Claude wk     62%    0.4     0.3   4d02h    3m
Codex wk      15%    0.6      –    5d18h   41m
PROJECT/SEAT           PANE  MODEL        TURNS/h  CACHED/h  CTX   SHARE
webapp                                       400     71.2M          64%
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

A public release needs the service in a public repo: see
[the product note](quota-product-note.md).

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

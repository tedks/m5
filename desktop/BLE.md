# Driving the M5 from a Linux host

`quotawatch ble` turns a `quota-snapshot/1` (see
`docs/specs/quota-service.md`) into the wire rows the M5StickC firmware
already understands, and can write them to the watch over Bluetooth LE.
The wire format is the phone's, unchanged: newline-separated
`Name:used:limit:unit`.

**Status: the encoder is tested; writing to real hardware is not.** The M5
does not enumerate on the dev host, so `ble send` has never been run against
a watch.

## Use

```sh
cd desktop
# print the rows for a snapshot (file path, or - for stdin)
python3 -m quotawatch.ble lines tests/fixtures/snapshot-host-a.json
token-usage snapshot | python3 -m quotawatch.ble lines -
ssh agenthost token-usage snapshot | python3 -m quotawatch.ble lines --source -
# or any quotawatch source spec, repeatable and merged (default:
# $QUOTAWATCH_SOURCES, else local); see README.md "Sources"
python3 -m quotawatch ble lines --source ssh:agenthost --source ssh:otherhost

# write them to the watch (needs bleak; see below)
token-usage snapshot | python3 -m quotawatch.ble send -
python3 -m quotawatch.ble send --address AA:BB:CC:DD:EE:FF snapshot.json
```

Once `quotawatch` (cli.py) exists, the same commands are `quotawatch ble
lines` and `quotawatch ble send`. Options: `--limit N` (0..12, default 6),
`--address ADDR` (skip the scan), `--timeout S` (the whole `send`, default 20, at least 6.6: 5 s are reserved for the scan, connect and write, 0.6 s for the source loader's grace and wake-up, and the sources load in the rest, so a slow source is dropped and reported while the others are sent; if loading still overruns its share, nothing is sent and `send` exits 1; the lines are built after the connection is up, just before the write, so a reading that resets or goes stale during the scan is not written),
and a hidden `--now TIME` that fixes the clock for tests. Under `cli.py` the
commands read `-` from and print to the streams `cli.py` passes in.

For the fixture `snapshot-host-a.json` at its own `generated_at`:

```
Claude 5h:91:100:%
Claude wk:62:100:%
Claude wk Fable:66:100:%
Codex wk:15:100:%
Agy 3p:100:100:%
```

## What a row is

One row per meter that is neither expired nor stale at the moment of sending:
not flagged `expired`, with a numeric `used_percent`, whose `resets_at` (if
any) has not passed, and whose `observed_at` is at most 6 hours old
(`contract.is_stale`: exactly 6 h still shows, one second more does not). Both
times are rechecked against the current clock, so an old snapshot whose
five-hour window has since reset, or whose reading has gone stale, drops that
row instead of showing a dead number. An unparsable `resets_at` or
`observed_at` drops the row. The watch cannot show "unknown", so a stale
meter is omitted rather than marked. Order: five-hour windows, weekly windows, the rest; each by id. The
number is `used_percent` rounded half up and clamped to 0..100; the limit is
100 and the unit `%`.

Firmware limits the encoder enforces (all in `firmware/src/main.cpp`):

| limit | value | where | what the encoder does |
|---|---|---|---|
| name | 1-15 bytes, no `:` | `sscanf("%15[^:]...")`, `char name[16]` | a longer name would make the firmware drop the row silently; labels are cut to 15 |
| name characters | printable ASCII | built-in TFT fonts | `:` and anything else outside printable ASCII becomes `?` (the contract's label rule already forbids both; this is a second line of defence for unvalidated input) |
| numbers | C `float` (`%f`) | `sscanf` | integers sent; the phone sends `22.0`, both parse alike |
| unit | 1-7 non-space bytes | `%7s`, `char unit[8]` | always `%` |
| rows | 12 kept, 6 per page | `MAX_QUOTAS`, `PAGE_SIZE` | `--limit` capped at 12; default 6 is one page |
| payload | 511 bytes | `char buf[512]` | `payload()` refuses anything longer instead of letting it truncate |

Framing matches the phone: rows joined by `\n`, no trailing newline, one
write. An empty payload is valid: the firmware clears its rows and shows its
"Waiting for phone..." screen.

The tripwire's open incidents are not sent. The firmware has no row type for a
count: a row with limit 0 shows an empty bar and, in the compact layout used
above three rows, prints the number and unit with no space (`2open`), and it
would take one of the six rows from a meter.

## Firmware behaviour worth knowing

- **53% and 59% display one lower** (52%, 58%). The firmware prints
  `(int)(used / limit * 100)` in single precision, and `0.53f * 100` is just
  under 53. The phone hits the same thing. Not fixable from the writer without
  changing the wire contract.
- **No per-row age.** The footer's "Ns ago" is the time since the last write,
  not since the meter was observed. A fresh write of a three-hour-old reading
  looks fresh. The stale rule bounds this at 6 hours; under that, the age is
  invisible on the watch.
- **Long names collide with the bar.** The bar starts at x=70 in the compact
  layout (font 1, 6 px a character, so about 11 characters fit) and at x=60 in
  the roomy one; a 15-character label such as `Claude wk Fable` is partly
  painted over by its bar. The row still parses.
- 99.6% becomes 100, which renders as a full red bar reading `100%`.

## One central at a time

The firmware runs one GATT server and restarts advertising only in
`onDisconnect` (`ServerCallbacks`); while any central is connected the watch
does not advertise, so a second central cannot find it by scanning. The phone
app keeps its connection open and reconnects on its own (up to three scans
after a disconnect).

So **do not run the phone and the Linux host as writers at the same time.**
While the phone holds the connection, `ble send` without `--address` reports
that no device is advertising. If the phone is in its reconnect window when
the Linux host disconnects, the two will take turns overwriting the display.
Turn off Bluetooth in the app (or on the phone) before using the Linux writer.

`ble send` connects, writes once, and disconnects, so between sends the watch
advertises again and its header shows the BT indicator as disconnected.

## Installing bleak

`ble send` needs the [bleak](https://github.com/hbldh/bleak) package (BlueZ
over D-Bus on Linux). Nothing else in `quotawatch` imports it, and
`ble lines` works without it. Install it in whatever environment runs
`quotawatch` (for example `pip install bleak` in a venv, or `python3Packages.bleak`
in Nix); nothing in this repo installs it for you.

## BlueZ notes (from documentation, not tried here)

- bleak talks to `bluetoothd` over the system D-Bus; the adapter must be
  powered (`bluetoothctl power on`). Whether an ordinary user may use it is
  the distribution's D-Bus policy: some allow the active local session, some
  require membership of a `bluetooth` group. No root is needed otherwise.
- The characteristic has no security requirement (created with default
  permissions, WRITE property only), so no pairing or bonding is needed and
  none should be attempted.
- The write is a write-with-response. Payloads larger than the negotiated ATT
  MTU minus 3 (20 bytes at the default MTU of 23) need a long (prepared)
  write; BlueZ performs one for write requests, and the ESP32 Arduino BLE
  library reassembles prepared writes before calling `onWrite` (from its
  source, not verified on this firmware build). The phone relies on the same
  path: `BleClient.kt` never requests a larger MTU. Six rows are well over 20
  bytes, so this path is always taken. Write-without-response would not
  work: the characteristic does not offer it, and it cannot exceed one MTU.
- Scanning filters on the service UUID `a1b2c3d4-e5f6-7890-abcd-ef1234567890`
  in the advertisement. If scanning finds nothing although the watch is idle,
  pass `--address` (find it with `bluetoothctl scan le`; the device name is
  `QuotaWatch`).

## What is untested

- Every part of `send`: scanning, connecting, the long write through BlueZ,
  error types bleak raises, and the timeout. It is written from bleak's
  documented API (`BleakScanner.find_device_by_filter`, `BleakClient`,
  `write_gatt_char(..., response=True)`).
- That BlueZ chooses a prepared write for these payload sizes.
- The firmware model in `tests/test_ble.py` is a reading of `parseQuotaData`,
  not the compiled firmware.

The source-level agreement between firmware, phone and this encoder (UUIDs,
separators, field order, name/unit widths, row and byte limits, write type)
is checked by `tools/ble_wire_contract.py`
(`bazel test //:ble_wire_contract_test`).

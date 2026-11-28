# Scraping

`quotawatch scrape` (also `python3 -m quotawatch.scrape` from `desktop/`)
reads the usage page you are already signed in to on claude.ai or chatgpt.com
and hands the quota service one `quota-observation/1` document. It is
optional. It covers what the service's native readers cannot: a reading when no
harness is running, and Claude's per-model weekly limits.

```
quotawatch scrape login claude              # a window opens; sign in, then close it
quotawatch scrape run claude --deliver cmd  # fetch off-screen, pipe to `token-usage observe`
quotawatch scrape parse codex body.json --observed-at 2026-11-12T15:00:00Z   # no display needed
```

`SERVICE` is `claude` or `codex`. `--deliver` is `stdout` (the default), `cmd`
(runs `token-usage observe` with the document on stdin), or `unix:PATH` (POSTs to
`/v1/observations` on the service's socket). `run` exits 3 when the profile is
signed out, 1 on any other failure, 0 on success.

## What is sent where

- **To the provider:** nothing of ours. `run` loads `https://claude.ai/settings/usage`
  or `https://chatgpt.com/settings/usage` in a browser profile you signed in to,
  and the page makes its own requests with its own cookies. A script installed in
  that page (on that origin only) keeps a copy of the page's own response from
  `/api/organizations/<org>/usage` (Claude) or `/backend-api/wham/usage` (Codex).
  It makes no request itself, and reads no cookie, header or token.
- **To the quota service:** the observation only: for each meter an id, a used
  percent, a window length and a reset time, plus the source name and when the body
  was seen. The parser drops everything else in the body, including plan names,
  dollar amounts, organization and account ids, and emails. The whole body
  reaches this process in memory, is never written to disk or logged, and never
  appears in an error message.
- **Anywhere else:** nothing. Other than the provider page's own loads (which
  include whatever third-party scripts and assets that page pulls in, as in any
  browser) and the local service, the scraper opens no connection.

## The login profile

Each service has its own WebKit profile (cookies, local storage, cache) in
`$XDG_DATA_HOME/quotawatch/webkit/<service>`, which is
`~/.local/share/quotawatch/webkit/<service>` by default. The directories are
created mode 0700, and the scraper refuses a profile path that is a symlink or is
owned by another user. The profile is a signed-in session to your account: treat
it like a password. To sign out and remove it:

```
rm -r ~/.local/share/quotawatch/webkit/claude    # or .../codex
```

Signing out on the provider's site (or revoking sessions there) also ends it.

## Needs

PyGObject with WebKitGTK: WebKit2 4.1 with GTK 3 (preferred), or WebKit 6.0 with
GTK 4. Both `login` and `run` need a display (`DISPLAY` or `WAYLAND_DISPLAY`);
there is no headless mode. `parse` needs neither.

## What is untested

- **The WebKit path has never been run.** `scrape_webkit.py` was written on a
  host with no display and under a rule of no live provider calls. Nothing has
  opened a window, loaded either site, signed in, or captured a live response
  through it. Its tests check only that the gi names, properties and signal
  signatures it uses exist in the installed typelibs (WebKit2 4.1 and WebKit 6.0
  were both present on the development host).
- Under WebKit 6.0 / GTK 4 there is no off-screen window, so `run` uses a window
  that is never presented. Whether WebKit renders the page there, and so whether
  the page requests its usage at all, is unknown. The Android app found that
  claude.ai does not render its usage panel in a zero-size view.
- The tests do cover the parsers (on the Android app's recorded bodies), delivery
  (to a fake runner, a real subprocess and a real Unix socket), the capture and
  login decisions, and the hook script, which runs in node against a fake page
  when node is installed.
- The service's reply to `POST /v1/observations` is assumed to be any 2xx on
  success. That has not been checked against a running service.

## Terms of service

This automates a signed-in web page. It reads only what the page already shows
you, at the rate you schedule it, but it is still automation of a consumer site:
the providers may not welcome it, and their terms may forbid it. The page and its
JSON can change without notice. When they do, the scraper stops with a
`shape_changed` or `not_usage` error and does not guess a number. Use it on your
own account, at a modest interval, or don't use it.

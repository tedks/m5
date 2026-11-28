# Is the quota service a product?

Short answer: worth releasing as free open source; not something to charge
for. Written 2026-11-28 alongside [the spec](quota-service.md).

**How good this evidence is.** The landscape below comes from about twenty
web searches made on 2026-11-28. No project page was opened and checked, so
star counts, dates and feature lists are what search results said about those
projects, not what the projects say. Treat every named tool as "reported to
exist and reported to do this". The demand and risk sections cite news
coverage and issue threads found the same way.

## Who has this problem

People on consumer subscription plans who run several coding agents at once
and hit the five-hour and weekly windows. When Anthropic introduced weekly
limits in 2025 it said fewer than five percent of subscribers would be
affected and described the target as people running agents around the clock
and several instances in parallel. That group is the market, and nobody has
sized it. Teams billed through the API are not in it: they already have
spend dashboards, budgets and OpenTelemetry exporters.

## What already exists

- **Single-user quota meters are a crowded, free category.** Menu-bar and
  status-bar gauges for Claude and Codex limits with reset countdowns are
  reported for macOS, Waybar and Windows, and each harness now has a built-in
  `/usage` or `/status`. A meter with a reset time is not a reason to choose
  this project.
- **Transcript-based usage reports** are led by one well-known CLI with a
  five-figure star count and no visible revenue.
- **The nearest neighbour** is a terminal "top for agents" that lists every
  Claude Code and Codex session with tokens and context, plus five-hour and
  weekly gauges.

The searches found nothing that does these, which is where this project is
distinct: a board of every agent session across several hosts with its tmux
pane and project; a tripwire for sessions burning quota by re-reading a huge
context; a versioned, counts-only snapshot that other tools can read; an
i3status segment; a wearable.

## Risks

- **Scraping.** Reading local transcripts and the harnesses' own status
  output uses no credentials and is defensible. Automating a logged-in usage
  page is the exposure: provider consumer terms restrict automated access,
  and Anthropic tightened its stance on third-party use of subscription
  logins during 2026. The scraper must stay off by default, clearly labelled,
  and removable without losing the rest.
- **Format churn.** The local fields this depends on are undocumented and
  have gone missing between harness releases more than once. Expect a break
  per provider every few months.
- **The providers may ship it.** Each already shows one account's meter in
  one session. A fleet view across providers is less likely to come from any
  one of them.

## Realistic ceiling

Hundreds to low thousands of stars, tens to a few hundred regular users,
sponsorship at most. The comparable tools found are all free.

## What a public release needs

1. **The service in a public repository.** Today it lives in a private
   dotfiles repo with machine-specific installers. Extract `token_usage`,
   the tripwire and the quota service into this repo or their own.
2. **Tests pinned per harness version**, on recorded and reduced transcript
   and status fixtures, so a format change fails a named test.
3. **A first-run path that needs no fleet tooling**: one command to run the
   service, one to show the board, no tmux or cron assumptions.
4. **The privacy statement, stated exactly.** The contract's structure is a
   tested property: no field for content, no full paths. What it cannot
   prove is listed in `contract.py`: short labels copied from the machine
   (host, session id, project, worktree and model names, a meter's source)
   and two one-line reason strings. The front page should say "counts and
   short labels only, enforced by a validator" and link that list rather
   than claim more.
5. **The scraper shipped separately or behind an explicit opt-in**, with the
   terms caveat next to the switch.
6. **Lead with the fleet board and the tripwire**, not the wearable.

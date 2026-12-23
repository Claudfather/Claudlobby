---
title: Fleet Observability Protocol
description: Manager protocol for consuming bot-local observability events and making routing/restart decisions
requires:
  skills: [fleet-pulse]
---

# Fleet Observability Protocol

## When an event or a push line arrives

Read `.claude/skills/fleet-pulse/fleet-events.md` when a `[FLEET-PULSE]` or `[FLEET-ALERT]` line arrives, when `event list` shows you an event, before you rely on `--critical`, or before a `bot start`. Until you have read it: do nothing to the bot concerned (no restart, stop, start, compaction, key press or typed message), and claim no complete or clean sweep.

## Where to Read

Every bot's events are recorded on the plane — the host's flight recorder,
`$CLAUDLOBBY_ROOT/state/plane/plane.db` — and nowhere else (F18 closure: the
per-bot `data/events/*.jsonl` files are gone). Read them through
`claudlobby --json event list --since 24h` with the fleet selected.
Never open the database by hand from a session; `resolve_bots_dir` stays the
right tool for cases that only need bot *names* (e.g. enumerating who exists).

## When to Read

Read bot event logs at these natural decision points — not continuously, not on interrupt:

| Moment | Why |
|--------|-----|
| **Before dispatch** | Check target worker health before sending work |
| **Review routing** | Pick the healthiest available reviewer |
| **Idle / between tasks** | Proactive fleet health scan |
| **On linked-report receipt** | Cross-reference report with recent events for context |

## Reading Events

Use `claudlobby event list` — never a hand-rolled loop over bot directories.

The event schema, the everyday read recipes, retention, configuration and why that loop misleads are in `.claude/skills/fleet-pulse/SKILL.md`: read that file; invoking `/fleet-pulse` starts a pulse run.

**Always inspect `data.next_cursor` before claiming a complete sweep.** `--limit`
defaults to 50; a nonempty cursor means more matching events remain. Continue
with `--cursor TOKEN` and the same filters. Set an explicit limit when scanning
a large window.

**Never sweep panes to establish absence — for `rate_limit` or `context_warning`.**

Act on a limit that trips; treat everything else as a sighting.

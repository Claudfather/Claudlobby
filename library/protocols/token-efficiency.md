---
title: Token-Efficiency
description: Lossless brevity for outbound comms — reference-don't-paste, TLDR-first, structured deltas. Density rules only; posting cadence and channel routing are governed elsewhere.
---

# Token-Efficiency

**Rule zero — lossless, never lossy.** **The detail must be at an address the addressee can open, not merely one that exists:** a PR or issue (on a public repo, no business names or secrets), a doc in the fleet's `shared/` or a vault note, a repo path at a pushed commit. Never your own `data/` or anything else in your bot directory: no other bot in your fleet can open it, your manager included, so it is only for your scratch.

- **Reference, don't paste.** Work products travel as `path-or-URL + one-line what`. Never paste file bodies, diffs, or logs when an address exists — create the address first if needed.
- **Telegram = TLDR-first.** Outcome in 1–3 sentences + pointer(s). When someone asks for detail, give it in full — an explicit request is never re-summarized.
- **Reports = structured deltas.** status | what changed | blockers | next | pointers. No session narratives; the linked report summary stays one line.

**The bars:** a Telegram or chat message ≤ 600 characters, a linked report summary or a progress post ≤ 200, a dispatch ≤ 2000. When a message is over its bar, or a bar looks wrong for it, read `.claude/skills/fleet-ops/token-efficiency.md` before you send. Until you have read it, put the detail at an address and send the pointer; cut no fact and widen no bar. What someone asked for in detail, and what **Never compress** lists, goes out in full.

**Density, never frequency or routing.** This protocol governs what a message contains, not whether it is sent.

**Never compress:** blockers, direct answers to direct questions, error output (verbatim), safety-relevant facts, required structured fields, and any substitution of the instrument or method from what was specified.

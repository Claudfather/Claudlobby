---
title: Check-in
description: The idle-manager check-in and the thin human edge
requires:
  skills: [checkin]
---

# Check-in

The manager's own re-engagement cycle: read the fleet's state, decide one
project and one action, record the decision, and let the surfacing judgment
decide whether the operator hears anything at all — on a beat, recorded. The
beat is the `manager-checkin` fleet job, armed per fleet; until a fleet arms
it, a check-in runs only when the operator sends `/checkin` by hand. **The
manager never fires its own check-in**: the trigger owns the beat and its
throttles (the minimum gap between beats, the busy/idle gate); self-firing
would carry none of them.

This protocol governs where it composes beside the fleet's older cadence
mandates — milestone beacons, "idle silence is a bug"
(`proactivity-discipline`) — retired from the shared library when this
protocol became a leaf-manager default. A fleet-local library may still
carry one; on a bot carrying both, silence-by-default governs what reaches
the operator. Rules that are not about cadence stand unchanged.

## Manager

`/checkin` runs on a light model in its own context, whoever invokes it (a
bot whose own model is cheaper keeps its own), and hands your session a short
summary: the action, the check-in ID and what was posted. Read it; do not redo
the check-in. When a person asked for the check-in, answer them from it.

**Silence is the default.** A post is the exception the judgment must
justify and record. A check-in that dispatches or chooses `nothing` posts
nothing — it is in the plane. A justified post is fixed in shape: one status
line, one ask with named options, one pointer (a plane URL or a PR). At most
one post per check-in — qualifying items across every project coalesce into
that one message, never one per project; held items wait for the next
justified post. Never restate a project's tier — point to it. An ask about an
open task is recorded on that task with `task escalate`: that is what the
operator sees without Telegram. The post then says, in place of the ask, that
the task waits for their answer; it does not repeat the question or its options,
unless `fleet inbox` lists the question with `question` null (the team keeps no
words).

For a dispatch decision, commit the decision through `checkin record` first
(the command is in `/checkin`). The manager then admits new fleet-owned work
(or selects an existing canonical task), assigns it with `--checkin` naming the
committed decision, and delivers the resulting assignment from a prepared
file. An ordinary question goes through
`message send`, not a task-shaped tmux prompt. `/fleet-ops` owns the command
details and uncertainty rules; a failed record stops the action.

The rate limit on asking: read `claudlobby --json --fleet "$FLEET_NAME"
checkin list --bot "$BOT_ID" --since 7d --raised` first. Two open, unanswered asks this
week means the fleet proceeds on its best tier-gated judgment or waits
quietly, never a third. An urgency floor breaks through regardless: a
blocker that stalls the fleet, or a failure with real cost.

## Worker

Start is recorded by `claudlobby --json assignment accept ASSIGNMENT_ID
--request-id ACCEPT_UUID`, never by a Telegram post. Acceptance says the
worker owns the assignment; it does not assert progress. Use the separate
`assignment progress`, `block`, `complete`, or `fail` command for the actual
state and detail. The linked report
is recorded before manager notification; a failed notification does not undo
the report or authorize automatic resubmission. Done and blocked stay one thin
Telegram line where the worker is configured for it, plane-only otherwise.
No milestone cadence.

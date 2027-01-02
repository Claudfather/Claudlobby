---
title: This computer's local reads (plane view)
description: Running the read-only JSON service on localhost and reading what it answers
---

# This computer's local reads — `claudlobby plane view`

A strictly read-only service over the plane db, on localhost, answering JSON: the
channel, tasks, bots, header totals (bots · working · need you · overdue — summed by
`/api/overview` itself, with the unconfirmed share of the bot count, a live poll that is
degraded or unavailable, and "no fleet recorded" rather than four zeros when the host
has recorded none), and an SSE live stream. It serves no page: every screen belongs to
the website, and [the front-end contract](../architecture/front-end-contract.md) lists
what a screen can read. It can observe everything and touch nothing: no non-GET route
exists (pinned by `tests/test_plane_view.py`), and every db connection opens `mode=ro`
with `PRAGMA query_only`.

## Run it

```bash
claudlobby plane view  # use the installation CLI, whose environment needs the [plane-ui] extra
curl -s http://127.0.0.1:8899/api/overview
```

Routine `/api/summary` and `/healthz` reads return recorder state and provenance without
counting retained history: `counts` is `null` and `counts_state` is `not_counted`, not zero.
For exact table totals, explicitly request the native `/api/summary?counts=true` diagnostic;
it returns `counts_state: counted` with the count object when successful. This expensive
read retains the ordinary query deadline and can time out on large history. A connected
session's summary does not offer this diagnostic query.

`/healthz` is a **data-freshness probe**: it answers 503 whenever the plane
db is absent or unreadable — including on a brand-new host where the
recorder simply has not written yet — so wire monitors accordingly. The
recorder state is a live daemon PROBE (typed handshake), never
socket-file presence.

Supervised: **enrolled by default since chunk N** — the Git update composes and
enrolls its units, because a read-only localhost
service reaches none of the four categories the defaults rule reserves for opt-in.
The current Git updater refuses removal of an existing native unit, so an
`enroll: false` edit is not a completed backout. Retain the installed configuration
until an operator has reviewed stopping the unit and its future enrollment. Knobs: `PLANE_VIEW_PORT`; `PLANE_VIEW_HOST` is the raw-bind dev fallback
only.

**It needs the `[plane-ui]` extra, and the compositor checks.** Where fastapi
and uvicorn do not import in the installation's environment, composition emits **no**
view unit at all and `claudlobby host doctor --switches` renders `plane-view` off
with the `[plane-ui]` extra as its arm line. That is the fold's F1:
"the unit exits saying so" is an honest failure for a hand run and a **crash
loop every 5s, forever** under `Restart=always` — and enrolling by default is
what turns the first into the second. The managed installation's checked-in `requirements-runtime.lock` includes fastapi and uvicorn;
[installation preparation](../getting-started.md) installs that lock.

## Capture policy and the channel

The channel answers message BODIES for rows recorded under `full` capture,
which is the **shipped default**. Under `metadata` a row carries its size and no words.

To keep shapes without words, opt out in `state/plane/capture.json` — host
wide with `{"*": "metadata"}`, or per fleet with `{"noisy-fleet": "metadata"}`
(a named fleet beats `*`). The mode in force is in three places: the
`capture config` rung of `claudlobby plane doctor`, each fleet in `/api/overview`,
and the trust read. A malformed file fails LOUD and
resolves to no mode at all, which matters more under a `full` default than it
did before: a silent fallback would store content an operator opted out of
keeping.

Either way the ledger is append-only, so **flipping capture starts words at
the flip and never retroactively** — and rows already recorded as metadata
cannot be recovered, because the body was dropped at the door.

Optional `state/plane/channels.json` maps raw carrier addresses to names
(`{"-100123": "Engineering group"}`) so a Telegram destination is never answered
as a raw chat id.

## Two fleets on one host (U, #1467)

A host that runs more than one fleet gets the **fleet dimension**: `/api/fleets`
lists the fleets, `/api/overview` sums each one and the host, and every read can be
scoped to one.

- **The list and the default.** `/api/fleets` lists every fleet from the registry's
  fleet identities (never a last-seen window, so a quiet fleet stays listed).
  `default` is the fleet whose *room* moved most recently — a
  communication sent by the fleet or to it.
  `_`-prefixed scope sentinels (the `_host` fleet the host probe emits under) are
  never fleets or participants.
- **One axis, every route.** `/api/tasks`, `/api/waiting`, `/api/keys`, `/api/finished`, `/api/identities`, `/api/channel`,
  `/api/search`, `/api/grid`, `/api/presence`, `/api/inventory`, `/api/org` and
  `/api/utilization` take `?fleet=<name>`. A fleet's bots are the aliases in
  `bot:<fleet>/…` — one case-sensitive rule on every arm (`queries.fleet_alias_range`
  in SQL, `inventory.fleet_of` in Python), so a fleet named `en_` cannot absorb
  `eng`'s bots and `Eng` is not `eng`. `fleet=` (empty) and `fleet=all` are the
  host-wide read. A fleet the plane holds **no identity for** (while it holds
  others) answers a typed `unknown` state naming the fleets it does hold — the
  plane's own rule, never a healthy empty room; a plane holding no fleet yet lets
  the name through to the route's idle state and its remedy. The grid and presence
  routes also accept a fleet the sampler knows from disk before its first row.
- **The fleet of a row.** `/api/identities` orders by last-seen and stamps `fleet` on
  every row (`inventory.fleet_of`, the one Python spelling of the axis), so a client
  parses no alias of its own. Humans belong to every room and no fleet.
- **Names.** A read scoped to one fleet answers bare names. Wherever two fleets meet —
  the `all` read, a cross-fleet thread, an all-fleets inventory — every bot reads
  `fleet/name` (`inventory.qualified_labels`), so a twin (`erlich` on both fleets)
  and a unique name are both unambiguous. Each channel message carries
  `sender_fleet` / `recipient_fleet` read off the parties' own aliases (never the
  fleet the row was emitted under) and a `cross_fleet` mark.
- **The overview.** Per fleet: `bots` (with the `provisional` part disclosed —
  actors no registry scan has confirmed; a mistyped dispatch target mints one),
  presence counts scoped to the room, `open` (**the matcher's rule**,
  `OPEN_ASSIGNMENTS_AT_SQL` per actor — the same count `claudlobby brief --bot`,
  fleet-pulse and `dispatch-overdue.py` show), `attention` and `overdue` (the
  attention queue's rows and its deadline arm), `orphaned` (the watchdog's
  `.spawn` split of what its own clock calls overdue; `null` with a reason when the view's root holds no bot
  directories for the fleet, or an overdue dispatch went to a bot whose folder,
  or the `data` folder in it, can't be opened), the newest report and the 24-hour report count,
  `last_activity_at` (ledger time) and the capture policy. The host card: recorder
  up/down, spool, rows, ingest lag with its state (`none` / `ok` / `warn` past
  120s, stamped by the API), and the host probe's newest facets (load, RAM, disk,
  thermal, under-voltage) — `null` until `plane-host-probe` has ever recorded. `version`
  is the installed commit, `null` when this copy doesn't know it.
  A figure whose source is absent is `null` with a reason, never `0`.
- **Unacked reports (chunk K).** A generated viewer runs
  `claudlobby --json fleet reports list --unacknowledged` and then
  `claudlobby fleet reports ack --through ACK_CURSOR --request-id UUID`, using the
  `ack_cursor` returned by the list. The ack records the viewer's read position
  as one `reports_acked` plane event on its actor; the event detail carries the
  `ingest_seq` reached. `claudlobby brief` remains a read-only view. A fleet's
  reports are ONE definition (`queries.FLEET_REPORTS_SQL`): report-class communications on its room
  axis, sent by the fleet or addressed to it. The card counts, through the same rule
  the brief lists (`plane-readers.unacked_rows`: terminal or status-less reports past
  the fleet's newest readable ack by any of its actors; a `progress` note never),
  "N unacked · acked by <bot> 2h ago"; a fleet that has never acked reads
  `no ack recorded` (`null` + reason), never a count of everything ever; a
  `reports_acked` row with no readable cursor is skipped, not a reset. The ack
  validates the served report prefix before recording and requires a committed
  plane fact; an uncertain recording must be inspected through its request UUID.

## Attention

`/api/tasks` shows one card per canonical fleet-owned Task, including queued
intake. Its task ID, state, and title come from the Task reducer; a current
assignment may add a deadline. The current assignment, prior assignments, and
message delivery evidence are shown separately: assignment or delivery status
is not task completion. Cards are not grouped by similar prose or dispatch
time. A queued Task has no current assignee and appears as fleet intake.

Attention reasons are dated by recorded events or
deadlines: a manager's escalation, failed or never-activated delivery,
overdue or stale work, a waiting blocker, or an unanswered nudge. Under metadata
capture a question may be withheld; the recorded attention reason remains.
Inspect the canonical Task with `claudlobby --json task show TASK_ID` and, when
a delivery message exists, its proof with
`claudlobby --json message receipt MESSAGE_ID`. A manager can explicitly
withdraw or reassign open work through `claudlobby task withdraw` or
`claudlobby task reassign`, using each command's required reason and fresh
request UUID.

The attention count covers Task cards needing attention, not assignment rows
or inferred broadcasts. `/api/tasks` selects the newest 200 Tasks in the
selected fleet room (or across fleets in the host-wide read), so the count and cards
describe that window. `truncated` warns that older work may still
need attention. `issue_count` and the labeled `issues` disclose unresolved
Task history; at most the first 50 issues are answered, and `issue_scope` says
whether they cover the answered Tasks or the selected fleet. In the host-wide read a
fleet whose Task records cannot be read is an `unreadable_team` issue, with its Tasks as
unresolved cards beside the other fleets' own; asked for by itself it refuses, and so
does the host-wide read when no fleet can be read. A zero card count
does not establish that older work or unresolved history is clear.

`/api/waiting` is the list of what a person has to answer: every waiting request and
raised question, however old its Task is. It names in `unread` each team that could not
be read in full. A request shows its target in the bot's own words whatever the team's
capture policy, as the approval card does; its conditions and reason stay on the card.

`/api/keys` is what the last key check found wrong: the open key problems of every team in the
applied configuration, with a key that several teams share as one row, and when each team was last
checked. `/api/jobs` is the installation's own failed jobs, by its service manager. Both have names,
kinds and times only. What a row says and how to read "all is well" from them is in the
[front-end contract](../architecture/front-end-contract.md#reads).

`/api/connectors?fleet=NAME` is one team's connectors and keys as they are now: what
`claudlobby --fleet NAME connector keys list` says, without the files that the values are kept in. The daemon never
reads a key file itself. For each answer it starts that command of its own installation, in a form
for a screen, and passes on what it printed. It makes one list at a time. When the command fails or
takes longer than 12 seconds, or when two others wait already, the answer's `state` is `unavailable`,
never an empty list.

`/api/finished?since=TIME` is what the teams finished at or after a moment the caller names, newest
first, 50 at a time, with each result's own words. TIME needs its zone; the host never works out
"today". `state=failed` and `state=cancelled` give those instead. It reads what ended since then, by
each end's own time, so it costs the same however long the team's history is.

## The grid answers raw terminals — operators only

`/api/grid` answers each bot's LIVE terminal verbatim (`tmux capture-pane`), and
`?focus=BOT` a taller one. The per-fleet `capture.json` policy covers recorded messages,
not this read. The trust boundary is the same as an operator running `tmux attach` on
the host.

Keep this service on localhost, and treat access to it as shell access to the host. To
stop answering terminals, turn the whole service off.

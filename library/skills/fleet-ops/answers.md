# Fleet-ops answers

The fleet-ops guide (`SKILL.md`) sends you here when you see what one of the headings below names. Follow that section before you act. `§X` means section X of `command-reference.md`, the page beside this one.

## Deadline watch: `attention` reads `overdue`, `orphaned`, `past_due` or `unknown`

**The deadline watch.** `claudlobby --json brief` gives each open assignment of
yours an `attention` (`work.items[].attention`, with a `status` and a `reason`).
Before its deadline an assignment reads `not_due`. After it, the watch reads your
progress reports: your newest `assignment progress`, on any assignment of yours,
keeps your past-deadline assignments dispatched before it out of `overdue` and
`orphaned` while it is under 45 minutes old (the default; an operator can change
it); one dispatched after it waits for a newer report. `block` is not progress.

| `status` | What it tells you | What changes it |
| --- | --- | --- |
| `not_due` | Before its deadline, or open-ended. | The deadline passes. |
| `overdue` | Past its deadline, no progress since its dispatch in the last 45 minutes, and your session has run since the dispatch. | You record progress, or the assignment ends. |
| `orphaned` (`respawned_after_dispatch`) | The same, but your session started after the dispatch, so the session that received it has ended. The assignment is still open and still yours. | You record progress, or the assignment ends. |
| `past_due` (`progress_grace`) | Past its deadline, held back by a progress report made since its dispatch and under 45 minutes old. | 45 minutes after that report it reads `overdue` or `orphaned` again; a newer report holds it back again. |
| `past_due` (`max_age_cap`) | More than 24 hours after the dispatch or, once the manager has moved the deadline, after the move or the new deadline, whichever is later: aged out, no longer flagged, and not resolved. | The assignment ends. |
| `unknown` | The watch could not read some of its evidence (the brief's `DEGRADED` section says which). It says nothing about the assignment. | The evidence becomes readable. |

`complete`, `fail` and `return` leave your open assignments. `block` keeps it
and changes nothing in the table.

## `delivery` reads `held`, or a bot is "restarting for an update"

**A teammate restarting for an update is never an owner decision.** An update or
a projects change restarts the team and brings every bot back on its own. While a
teammate is down for it, `message send` to that teammate answers `delivery=held`:
the update delivers the message once, in order, when the teammate is back, then
tells the manager the team is back. Fleet status reads "restarting for an update"
meanwhile and `bot start` refuses until the bot is back. The manager stops first,
so a report to it in that window fails as usual: submit it again once the manager
no longer reads restarting. Otherwise wait; do not resend, start the bot,
escalate, or ask the owner about it.

## `notification_failed`, `delivery_unknown`, `delivery_failed`, `recording_degraded`, or exit 5 or 11

If a report commits the task transition but manager notification fails, that
transition still stands: inspect the returned recording and notification
outcomes, and do not submit a second report under a new UUID. A report rerun
with its UUID and `--retry-uncertain`, linked or unlinked, makes one new
notification attempt under the same message ID, refused once a submission is
recorded. It types nothing while the manager's pane is busy or unreadable,
checked again just before its first keystroke, so only a turn that starts while
the text is being typed can still receive it. A plain rerun repeats no attempt;
`transport_reason` and `request show` carry the transport's reason.

When there is no assignment to report against, submit an explicitly unlinked
report to your own fleet manager. It sends a report message and does not
transition a task: §Reports.

Retain that UUID for the same report. If its outcome is uncertain or exit 11,
inspect the recorded request and transport outcome; do not automatically
resend or mint a new UUID.

A report also fails while the manager is "restarting for an update": the section
above says when to submit it again.

## A message from `human:NAME`

A reply to a human sender (`human:NAME`) is recorded on the plane and carried by
nothing: it reports delivery `not_requested`, there is no receipt to wait for,
and the human reads it with `message wait MESSAGE_ID --for reply`. Retain a new
UUID for this reply and use that same UUID to inspect an uncertain outcome:
§Messages.

## A read that comes back empty, `degraded`, `unknown`, or without the value you asked for

The brief defaults to your bot and combines mission, open work, workstreams,
reports and recent alerts. Its `data.brief.work` uses canonical task IDs; inspect
`data.brief.degraded` and `data.brief.work.issues` before treating an empty view as clear.
Its `reports` fields are in §Reads.
`--bot BOT` changes only the view. It does not change your caller identity.
The session, supervision, log and utilization reads are in §Session and supervision reads. A missing bot log is
different from an unreadable source. Native state and recorded activity are
separate observations. `claudlobby --json fleet uptime --window 24h` reports each
bot's up share of observed time beside the share observed; unobserved time is
neither downtime nor health.
A bot with no
observed BUSY/IDLE duration is unknown, not idle.

The token-count reads are in §Usage reads. Inspect `coverage` before using
counts; quota and reset time are unavailable without a provider observation.
Ordinary and boot briefs do not scan transcripts.

# Fleet-ops command reference

Reference that the fleet-ops guide (`SKILL.md`) points to: command forms, flags, what each command does and what each read prints. The guide keeps every rule; this file adds none.

## Request IDs

On the guide's request-UUID command (the fenced `python3 -I` line):
It needs only `python3`, on Linux and macOS alike, and prints the
lowercase form the CLI requires. `-I` keeps the current directory off the import
path and ignores `PYTHON*` variables, so a `uuid.py` in a checkout under review
cannot run in place of the standard library's.

## Reads

Use `claudlobby --json library list` to discover available skills, guardrails,
expertise and other composition components.

```bash
claudlobby --json brief
claudlobby --json fleet inbox
claudlobby --json task list
claudlobby --json task list --match "WORDS"
claudlobby --json task show TASK_ID
claudlobby --json task reviews OWNER/REPO --pr N
claudlobby --json assignment show ASSIGNMENT_ID
claudlobby --json workstream list
```

On `task list --match`: the tasks, in every state, that hold each of the words in their title,
request, reports, questions or reasons. `matched_in` says where; `task show` holds the texts.

On `task reviews`: `data.prs[].opened_by` is the bot (`bot:FLEET/NAME`) whose recorded
`gh pr create` opened the PR, and null when no record of this computer names one: a person,
another computer or another tool opened it.

`claudlobby --json brief --start` makes the brief's reads, checks and refusals and gives an answer of limited size,
for a session that has just started: whole counts, the most urgent rows, and beside each list that is cut
the command that lists all of it. `claudlobby --json workstream list` lists every open task of each workstream,
and the command given for the computer's alerts is the operator's. `--boot` and `--usage-since` do not go with it.

On the brief's `work`:
Each item names its task's workstream (`workstream_id`, null for a task in no
workstream), and the text view groups the open tasks by workstream.

How far an assignment's instructions got is its `instructions_state`: in `assignment show`,
in the brief's `work.items[].assignment`, in `fleet status`'s `work_assignments`, and by
assignment ID in the inbox's `work.instructions_states`. The newest delivery counts.
- `none`: no delivery is on record.
- `waits`: nothing was typed yet, and they go in by themselves once the bot is free
  (`assignment deliver --when-idle`), or once its input box takes them. `assignment show`
  has the end of the wait under `delivery.waiting`.
- `typed`: they were typed, or may have been, and nothing shows yet that they arrived.
- `received`: they arrived. That is not the bot's acceptance.
- `not_in`: every attempt failed, or they arrived cut or altered.
- null: the record can't tell (an older assignment that names no message, or a delivery
  without an attempt on record), or a person holds the assignment.

On the brief's `reports`:
Unacknowledged report rows (`reports.unacked`) are in the fleet manager's view only, the
oldest 50; any other view carries their number (`reports.count`) and the command that
lists them (`reports.list_command`).

## Session and supervision reads

For current session and supervision evidence, use `claudlobby --json fleet status`
or `claudlobby --json bot status BOT`. Each bot's `context` there is the input,
cache-read and cache-write tokens of its newest main-chain call, with that
call's time, read from its transcript; `tokens` is null with a `reason`, never 0,
when the transcript cannot answer, and `compacted_after` names a compaction
written since that call. `context.model` is the model that answered that call,
null whenever `tokens` is. `claudlobby --json bot session BOT` reads
the selected private session and native enrollment; it does not inspect another
process by name. Use `claudlobby --json bot logs BOT` or the manager's
`claudlobby --json fleet logs` for bounded file tails.

Each bot there also has `process`, null with no session listed: `age_secs`, how long
the session's process has run; `resident_kib` and `swapped_kib`, the memory of it and
the processes below it (`swapped_kib` is null on a Mac); `reason`, why there is no age
or size. `idle_cpu_pct` is the percent of one core that process alone took between two
idle looks of keepalive with no turn between, read at `idle_cpu_at`; null until there
is such a reading.

`claudlobby --json fleet utilization` says who got the fleet's work: for each bot,
over the last 24 hours and the last 7 days, the tasks it got, how they ended, the
median time to that end and the time it had no open task, beside its busy share and
observed seconds from Plane heartbeat samples. Useful before several tasks are handed
out, and for a look back at the week: `got_nothing` names the bots that got no task,
the manager left out, and `secs_without_open_work` shows who had room. `work_meaning`
says what each count is; null is unknown, never 0, and a median is also null when
nothing ended.

`claudlobby --json fleet reconcile` reads declared, enrolled, and session state
separately without repairing it.

## Usage reads

When token counts are needed, run `claudlobby --json bot usage BOT --since 24h`,
`claudlobby --json fleet usage --since 24h`, or
`claudlobby --json brief --usage-since 24h` for the brief viewer's concise
summary. These on-demand reads cover only configured accounts' current bot
directory transcripts in the selected window.
`claudlobby --json bot usage BOT --calls N` also lists the newest N main-chain calls of the bot's newest own session in the window (20 when N is left out, at most 100), each with its context, its growth over the previous call and the rows stored before it; `ended` says where the read stopped.

## Bot lifecycle

```bash
claudlobby --json bot start WORKER
claudlobby --json bot restart WORKER
claudlobby --json bot restart WORKER --fresh
claudlobby --json bot stop WORKER
claudlobby --json bot stop WORKER --reason "parked until the review lands"
claudlobby --json bot stop WORKER --now
claudlobby --json bot stop WORKER --now --reason "parked until the review lands"
claudlobby --json bot stop WORKER --cancel
```

`start` is idempotent when the selected bot's session is already ready; use
`restart` for an intentional bounce: it waits for an idle prompt, continues the
same conversation and ends with a fresh bridge/session readiness check.
`stop` lets the bot finish its step, then de-enrolls supervision and stops the
session, so keepalive cannot revive it; a later `start` is explicit
re-enrollment. A bot with nothing running stops in the same call. Read
`data.state`: `stopped` is down, and `stopping` is **not down yet**.
`data.waits_for` says what it waits for, and it stops within about a minute of
that ending. There is no time limit. Do not repeat the command: `bot status
WORKER` shows the wait. Until it is down, new messages to it are refused and
nothing restarts it.

With `--fresh`, `start` and `restart` begin a new session, and `data.saved_handoff`
says what it gets of the last one: `read`, it is told to read the saved handoff;
`too_old`, `no_command` or `none`, nothing; `unknown`, not checked.
`data.saved_handoff_age_s` is the handoff's age.

A refusal with `data.left_alone` (`until`, `by`, `reason`) means a note keeps the
bot from being started, stopped, restarted or compacted until then; nothing was
done. `by` and `reason` are null for a note that can't be read. `fleet status`
shows the note (`left_alone`).

`--now` stops the bot at once, even in the middle of a step, also while a plain
stop is waiting. Use it when the bot must be down before your next command, and
go on only when `data.state` is `stopped`: while another command or an update
runs it is refused as a `conflict`, and the stop comes right after that.
`--cancel` takes back a stop that is still waiting, and so does `start`. A stop
that a person asked for is theirs: none of the three changes it, and `--now` is
then refused as a `conflict` that says so. Type both flags after the bot's name,
as above: the manager's permissions do not cover them in front of the name.

`stop` also records the stop, with an optional `--reason`, so fleet-pulse raises
no alert for the bot and shows it as stopped; `start` removes that record.
Read `data.recording`: `degraded` means the record or its plane row did not
land, and running the same stop again records it. A start that returns
`data.stop_record_kept: true` could not remove that record: until it is
removed, a loss of the bot's unit reads as a deliberate stop.

For a slow bridge, `bot restart WORKER --ceiling SECONDS` overrides the
per-bot readiness budget with a positive number.

Use `claudlobby bot start --help`, `claudlobby bot stop --help`, or
`claudlobby bot restart --help` for the exact syntax. A manager can request a
worker's handoff without stopping it with
`claudlobby --json bot handoff WORKER`. Only `data.handoff=saved` confirms a
fresh handoff file; `skipped` and an unavailable result do not. The request
waits 30 s and a handoff often takes minutes: after `unknown` with reason
`timeout`, `claudlobby --json bot handoff WORKER --check` sends nothing and
reads the handoff file against the request, as `saved` (written since),
`pending` (not yet) or `unknown`. Do not request another handoff while it reads
`pending`. The request does not commit a Plane record.

Use `claudlobby --json bot interrupt WORKER` to submit one Ctrl-C to a
worker's selected private session, or `claudlobby --json bot compact WORKER`
to submit `/compact`. A successful result means only that the control was
submitted; inspect the session before claiming interruption or compaction.
An unknown result may have reached the pane, so do not automatically retry.
Do not compact workers by hand between tasks: a worker's own close asks for its
compaction at about 250k tokens or more (`context-management`).

For your own compaction, name yourself:
`claudlobby --json bot compact BOT --request-id UUID`. It records a request and
types nothing; keepalive types `/compact` once your turn has ended. With
`--carry-on` after the UUID, keepalive then sends you one line, "Your compaction
is done. Carry on with your open work.", unless a turn has begun by then. If no
proof of it came, or the request expired, the line says so and that you can ask
again. Without the flag you stay idle until somebody writes to you. On a request that is
already pending, your close's included, the flag adds the line to that one.
`--cancel` withdraws a pending request.

Permanent removal is not available: `bot remove` refuses, because the Git
updater does not yet support roster changes. Keep the bot's declaration and
state as they are. To take a bot out of service, use `bot stop` with a
`--reason`: it keeps the bot declared and can be reversed with `bot start`.

## Fleet sweeps and alerts

The manager can operate its workers serially with one standalone call:
`claudlobby --json fleet start --workers`,
`claudlobby --json fleet stop --workers`, or
`claudlobby --json fleet restart --workers`. The stop lets each worker finish its
step: `state: "stopping"` means that it waits, and the computer tries again every
minute. End it with `--now` to stop them at once, or with `--cancel` to take back
the stops that still wait; a stop that a person asked for stays as it is. A generated manager must keep
`--workers` so the sweep cannot stop its own caller midway; whole-fleet sweeps
belong to an operator outside the fleet. A partial sweep reports completed bots
and the failed bot; inspect those outcomes before retrying.

The manager can run `claudlobby --json fleet reload` to refresh the selected
plugins and mark running bots for reload when idle. Read `plugins_refreshed`
and `bots_marked` in the result. This command does not compose configuration
or change enrollment; authored configuration changes need the operator's
`claudlobby config apply`.

The manager can run `claudlobby --json fleet pulse` for a fleet health sweep.
`data.tick == "completed"` means the sweep finished; inspect its summary for bot health.
Read recorded pulse events with
`claudlobby --json event list --since 24h --source pulse`. Read
`data.items`, `data.coverage`, and `data.next_cursor`; use `event show EVENT_ID`
for one complete recorded event.

The selected manager may send a fleet alert or notice with
`claudlobby --json fleet notify --level alert --event EVENT --message TEXT`.
The configured manager pane and Telegram alert channel are attempted
independently. Inspect `recording`, `manager.status`, and `telegram.status`:
submission or carrier acceptance does not prove a person read it. A recording
outage returns `recording_degraded` after the bounded channel attempts; inspect
the results and do not automatically resend. Ordinary messages use `message
send` and never imply a fleet alert.

## Workstreams

The current manager can use
`workstream open/progress/renew/block/unblock/close/prune` with a retained
`--request-id UUID` for each mutation. `renew` extends the lease without
crediting progress. Inspect `workstream show ID` and the brief's blocked waits
after an uncertain recording; replaying a UUID never sends a notification.

Flags of the `workstream` verbs:
`block ID --on
human:NAME --note TEXT` records a declared wait; `unblock ID --note TEXT`
restores that same ID to active. `open --id` refuses the `ws_<32 hex>` form,
which only a task's own workstream takes, and those do not count toward the
active cap. `open --plan DIR` shows the plan that `/claudna:forge` wrote in that
folder as a goal with one task per slice. Without a terminal it records nothing
until the same call comes with the code it printed, `--as-shown CODE`, and a
`--request-id UUID`. `close ID [--status done|abandoned]` refuses while a task in the
workstream holds a live assignment, or is one the task reducer cannot resolve,
and names each: end it first. Otherwise the close withdraws the workstream's
queued tasks in its own batch, one row each naming the close, and prints them.
`close ID --dry-run` records nothing and prints the refusal or the tasks.

## Task lifecycle

```bash
claudlobby --json task admit --title "Concrete outcome" --request-id ADMIT_UUID
claudlobby --json task admit --title "Its follow-up" --workstream WORKSTREAM_ID --request-id ADMIT_UUID
claudlobby --json task show TASK_ID
```

Without `--workstream`, admit records the task's own workstream in the same
batch: `ws_` and the task ID's 32 hex digits, titled like the task and owned by
the fleet's manager. With it, the task joins that workstream, and admit refuses
one that is archived, closed by the manager, or closed because every task in it
has ended or moved out. So file a related follow-up with the first task's
`data.workstream_id` before that task closes. `task admit`, `assign`, `reassign`,
`withdraw`, `move`, `escalate` and `nudge`, and `assignment accept`, `reschedule`
and each report, print the task's `workstream_id`.

```bash
claudlobby --json task move TASK_ID --workstream WORKSTREAM_ID --reason TEXT --request-id MOVE_UUID
```

The manager, or a local person, moves open work into another open workstream of
its fleet and project. One `task_moved` row names the task, the workstream it
left, the one it joined, who moved it and why, and every read takes the task's
workstream from its newest move. It refuses a target that is archived or closed.
A workstream whose last open task moves out reads closed: `done` if a task it
still holds completed, else `abandoned`. Nothing can join it after that, the
moved task included, so moving the task back cannot undo a mistaken move.

The manager can inspect `task withdraw --help` and `task reassign --help` for
reasoned changes. When open work waits on something outside its worker, the
manager moves its deadline on the same assignment, recording only:
`claudlobby --json assignment reschedule ASSIGNMENT_ID --expected-by RFC3339|none --reason TEXT --request-id UUID`.

The manager records a request for human guidance, including before assignment,
with `task escalate TASK_ID --question "The decision needed" --request-id UUID`.
Escalation leaves the task open; recording it does not prove a human was
notified. The question then waits until a person answers it, it is taken back or
the task ends, whatever else is recorded on the task. At most 10 questions wait on
one task, and `task escalate` refuses the next: take one back, or put what you want
to ask into one question.

Where the person chooses between a few ways, give the question its choices: two to
four, each with a short name and, if it helps, one line about it, and the number of
the one you would take.

```bash
claudlobby --json task escalate TASK_ID --question "One mailbox or several?" --choice "One shared mailbox" "Everybody reads the same inbox." --choice "A mailbox each" "Everybody has their own." --recommended 1 --request-id UUID
```

A name has up to 40 characters and a line up to 120. The person picks one, and can
add something or answer in their own words, so "Something else" is no choice. A
question that needs their own words has no choices.

```bash
claudlobby --json task question show QUESTION_ID
claudlobby --json task question withdraw QUESTION_ID --request-id UUID
```

`fleet inbox` lists each waiting question with its `question_id`. `show` gives its
`state`: `waiting`, `answered` with the `answer` and who gave it in `ended_by`,
`withdrawn`, `task_ended`, or `passed` for an older question whose task moved on.
It gives the question's `choices` too, and `chosen` for an answered one: the name of
the choice the person took, or null for an answer in their own words. Such an answer
begins with that name; what they added follows on the next line.
`answer_withheld` means that the team keeps no words, so only the message has them.
Take a question back when the answer reached you another way or you no longer need
it: nothing else closes it while its task is open. An answer that says yes to a
merge, deploy, spend or delete is still not that permission: request it with
`task permission request`.

The manager records a nudge on an open task, such as one an operator
asks for, with
`claudlobby --json task nudge TASK_ID --reason "Why this needs attention" --request-id UUID`;
`--by ACTOR` records whose request it was. The task fact and manager request
commit before notification. Inspect the notification outcome; replaying the same
request does not resend an uncertain message.

```bash
claudlobby --json task assign TASK_ID --bot WORKER --request-id ASSIGN_UUID
claudlobby --json assignment show ASSIGNMENT_ID
claudlobby --json assignment deliver ASSIGNMENT_ID --text 'Instructions for this assignment' --request-id DELIVER_UUID
```

Use `--file FILE` in place of `--text` to send instructions already in a UTF-8 file.

`data.checkout` is there when nothing was fetched for 3 days or more into the worker's
checkouts of the task's repository under its `projects/`: the newest (`folder`,
`branch`, `detached`), `checkouts`, `not_fetched_since`, `days` and `note`. Without
it, that is not so or could not be told.

```bash
claudlobby --json assignment accept ASSIGNMENT_ID --request-id ACCEPT_UUID
claudlobby --json assignment progress ASSIGNMENT_ID --summary "Started the review" --request-id PROGRESS_UUID
claudlobby --json assignment complete ASSIGNMENT_ID --summary "Reviewed the change" --request-id COMPLETE_UUID
claudlobby --json assignment show ASSIGNMENT_ID
```

For each handoff, the manager runs `task reassign TASK_ID --bot BOT --reason
TEXT --request-id UUID` and retains the returned successor assignment ID. Send
instructions for that exact assignment with `claudlobby --json assignment deliver
ASSIGNMENT_ID --text 'Instructions for this assignment' --request-id UUID` before
the worker accepts it. Reassignment preserves the task and workstream; it does
not itself deliver instructions. The manager's own final assignment needs no
delivery to another bot. If review requests changes, reassign the still-open
task to the engineer instead of admitting a duplicate. A completed task cannot
be reassigned; when all tasks in a workstream have ended, it refuses new tasks
joining it.

When the task had an earlier assignment, the first delivery of the new one also
carries the task's history, under your words and under a heading of its own: the
title, the first request, the reason of the handoff, and the earlier reports with
their links, the newest first. It is at most 2,000 characters long, and its last
line counts what was left out and names the command that shows the task.
`data.history` says how much went along; without it, none did.

## Delivering a review

```bash
claudlobby --json task review OWNER/REPO --pr N --commit FULL_SHA --approve --body-file FILE --assignment ASSIGNMENT_ID --request-id UUID
claudlobby --json task review OWNER/REPO --pr N --commit FULL_SHA --request-changes --body-file FILE --assignment ASSIGNMENT_ID --request-id UUID
```

Bots only, never the bot on record as having opened the PR, and only on the PR's newest commit while it is open.
The file holds your findings without a verdict line. In order, the command posts one signed review
(always as a comment, never as GitHub's own approval), files the reviewed report with its address, and
sets the commit status `Team review` from what `task reviews` then resolves.

Always give `--assignment` with the assignment the review is for. The report is filed there as progress:
the manager is told, the task stays open, and an approval card and the finished tasks find the verdict.
File no second report. Add `--ends-task` only when the review ends the whole task. Without an assignment
the report goes to the fleet manager and is on no task, so a card doesn't show it.

The status:

| Status | When |
| --- | --- |
| `failure` | any reviewer's newest verdict asks for changes, whichever commit it was on |
| `success` | otherwise, you approved this commit, and somebody else is known to have opened the PR |
| `pending` | otherwise, you approved this commit, and nothing says who opened the PR |

A bot can set this status itself, the reviewed bot included, so only a person's own approval on
GitHub is independent. Where the login may not set a status, the review and the report stand and the
command says so. Run again, it finds what is already done and does only the rest; the status is set again.
It says what held when the last review was delivered. `task reviews` is what counts.

## Deadline watch

On the guide's deadline watch (`work.items[].attention` in the brief):

| `status` | What it tells you | What changes it |
| --- | --- | --- |
| `not_due` | Before its deadline, or open-ended. | The deadline passes. |
| `overdue` | Past its deadline, no progress since its dispatch in the last 45 minutes, and your session has run since the dispatch. | You record progress, or the assignment ends. |
| `orphaned` (`respawned_after_dispatch`) | The same, but your session started after the dispatch, and after its instructions last went in, so the session that received them has ended. The assignment is still open and still yours. | You record progress, or the assignment ends. |
| `past_due` (`progress_grace`) | Past its deadline, held back by a progress report made since its dispatch and under 45 minutes old. | 45 minutes after that report it reads `overdue` or `orphaned` again; a newer report holds it back again. |
| `past_due` (`max_age_cap`) | More than 24 hours after the dispatch or, once the manager has moved the deadline, after the move or the new deadline, whichever is later: aged out, no longer flagged, and not resolved. | The assignment ends. |
| `unknown` | The watch could not read some of its evidence (the brief's `DEGRADED` section says which). It says nothing about the assignment. | The evidence becomes readable. |

## Reports

```bash
claudlobby --json fleet reports submit --status completed --summary "Completed the review" --request-id REPORT_UUID
claudlobby --json request show REPORT_UUID
```

## Messages

```bash
claudlobby --json message send --to WORKER --text "A concrete question" --request-id UUID
claudlobby --json request show UUID
claudlobby --json message show MESSAGE_ID
claudlobby --json message receipt MESSAGE_ID
```

```bash
claudlobby --json message reply MESSAGE_ID --text "The requested answer" --request-id REPLY_UUID
claudlobby --json request show REPLY_UUID
```

`message send` and `message reply` take `--when-idle [MINUTES]` too (120 without a
number, at most 1440). For a recipient that is not free the answer reads
`delivery=held` with `held_for`, `held_until` and `waiting_before`; the message goes
in once when it is free, and `message receipt` and `request show` have it under
`waiting`. If it does not go in, the framework tries for a day to tell the sender why.

`delivery=held` with `held_for=box` comes without that option. The recipient's input box
took nothing, and nothing was typed: `transport_reason` says why, for an assignment's
instructions `reason`. The text now waits up to 120 minutes and goes in once, as soon as
the box takes it, into a bot that runs Claude also while it works. A later message of
yours to the same bot goes in behind it, and its answer names no reason. Do not send
either again.

The same text to several bots of one team is one command with `--to` for each, up to 10:

```bash
claudlobby --json message send --to WORKER_A --to WORKER_B --text "A note for both" --request-id UUID
```

Each gets a message of its own, one after the other. `data.recipients` has the request
ID, the message ID and the `delivery` of each, and `request show UUID` has them later. If
one name is wrong or belongs to another team, nobody gets the message. The exit is 0 when
every message is received or held. After 90 seconds no further send begins, and the one
that runs goes to its end: with many bots, give the call a longer shell limit. Those left
read `not_started`, and the exit is 8 when nothing else went wrong. The same command with
the same UUID goes on with them, with `--retry-uncertain` it also tries those that read
`failed`, and nobody gets the message twice.

`message show` tells the bot that sent a message, and an operator, the request ID it
was sent with: `data.message.request_id`, null where none is recorded.

## Orientation reads

`bot show BOT` answers what a bot has at hand: its role and manager, the `role` its
team file gives it (`data.bot.declared.role`), and what is
composed into it (`data.bot.effective_configuration.equipment`: skills, MCP
servers, protocols, guardrails, principles and the rest). Its
`effective_configuration.precompact` says which `PreCompact` hooks the compose gives
the bot: `claudron_session_loop` (the composer's own test, in `bot.conf` as
`CLAUDRON_SESSION_LOOP`), `claudna_precompact_reflect`, and the composed settings'
`PreCompact` commands, each named `claudron` or `other` and identified by SHA-256,
with `matches_declaration` false where the settings are older than the declaration. A
plugin's hooks and the account's own settings are not listed. `bot capabilities BOT`
adds its permission rules as SHA-256 hashes, the arguments withheld, and is about
four times as long; read it to compare rule sets, not to learn the equipment.

`bot show BOT` also gives `claude_md_size`: the size in characters of the CLAUDE.md
a fresh compose writes, beside the 150,000 warning line, the five largest parts
(one row each, in the order `columns` names), `rest` (the template and the fleet
configuration), `unattributed` (source text it does not hold as written, normally
0), and `installed_matches` for the installed file, `null` when there is no
readable installed file. `--parts` lists every part, and also `not_found`. A
compose that fails reads `unknown` with its reason.

`project list` and
`project show PROJECT` read the fleet's declared projects: key, title, repos,
validation tier (how work in them is closed) and mission file. A manager's
CLAUDE.md carries that table; a worker reads it here. `project show` also says
how the project stands, in `work`: what waits for a person, its open goals, its
open tasks with who has them, and the last that ended.

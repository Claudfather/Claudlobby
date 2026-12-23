---
name: fleet-ops
description: "Use when fleet work or a framework message reaches you, or before you read, admit, assign, deliver, accept or report fleet work, message another bot, or mint a request ID. Covers the canonical claudlobby CLI for managers and workers, and how to verify each recorded result."
tool_grants:
  - "Bash(python3 -I -c 'import uuid; print(uuid.uuid4())')"
  - "Bash(claudlobby --help)"
  - "Bash(claudlobby brief --help)"
  - "Bash(claudlobby library list --help)"
  - "Bash(claudlobby config explain --help)"
  - "Bash(claudlobby task list --help)"
  - "Bash(claudlobby task show --help)"
  - "Bash(claudlobby task reviews --help)"
  - "Bash(claudlobby task admit --help)"
  - "Bash(claudlobby task assign --help)"
  - "Bash(claudlobby task withdraw --help)"
  - "Bash(claudlobby task reassign --help)"
  - "Bash(claudlobby task escalate --help)"
  - "Bash(claudlobby task nudge --help)"
  - "Bash(claudlobby workstream --help)"
  - "Bash(claudlobby bot status --help)"
  - "Bash(claudlobby bot session --help)"
  - "Bash(claudlobby bot logs --help)"
  - "Bash(claudlobby fleet status --help)"
  - "Bash(claudlobby fleet logs --help)"
  - "Bash(claudlobby fleet uptime --help)"
  - "Bash(claudlobby fleet utilization --help)"
  - "Bash(claudlobby bot usage --help)"
  - "Bash(claudlobby bot start --help)"
  - "Bash(claudlobby bot stop --help)"
  - "Bash(claudlobby bot restart --help)"
  - "Bash(claudlobby bot handoff --help)"
  - "Bash(claudlobby bot interrupt --help)"
  - "Bash(claudlobby bot compact --help)"
  - "Bash(claudlobby bot automation --help)"
  - "Bash(claudlobby fleet usage --help)"
  - "Bash(claudlobby fleet start --help)"
  - "Bash(claudlobby fleet stop --help)"
  - "Bash(claudlobby fleet restart --help)"
  - "Bash(claudlobby fleet reconcile --help)"
  - "Bash(claudlobby fleet reload --help)"
  - "Bash(claudlobby fleet pulse --help)"
  - "Bash(claudlobby fleet notify --help)"
  - "Bash(claudlobby event list --help)"
  - "Bash(claudlobby event show --help)"
  - "Bash(claudlobby assignment --help)"
  - "Bash(claudlobby assignment show --help)"
  - "Bash(claudlobby assignment accept --help)"
  - "Bash(claudlobby assignment deliver --help)"
  - "Bash(claudlobby assignment reschedule --help)"
  - "Bash(claudlobby assignment progress --help)"
  - "Bash(claudlobby assignment block --help)"
  - "Bash(claudlobby assignment return --help)"
  - "Bash(claudlobby assignment complete --help)"
  - "Bash(claudlobby assignment fail --help)"
  - "Bash(claudlobby message show --help)"
  - "Bash(claudlobby message receipt --help)"
  - "Bash(claudlobby message wait --help)"
  - "Bash(claudlobby message send --help)"
  - "Bash(claudlobby message reply --help)"
  - "Bash(claudlobby fleet reports submit --help)"
  - "Bash(claudlobby fleet reports list --help)"
  - "Bash(claudlobby fleet reports ack --help)"
  - "Bash(claudlobby fleet inbox --help)"
  - "Bash(claudlobby request show --help)"
  - "Bash(claudlobby --json context show)"
  - "Bash(claudlobby --json library list)"
  - "Bash(claudlobby --json config explain)"
  - "Bash(claudlobby --json config explain *)"
  - "Bash(claudlobby --json brief)"
  - "Bash(claudlobby --json brief *)"
  - "Bash(claudlobby --json task list)"
  - "Bash(claudlobby --json task list *)"
  - "Bash(claudlobby --json task show *)"
  - "Bash(claudlobby --json task reviews *)"
  - "Bash(claudlobby --json assignment show *)"
  - "Bash(claudlobby --json message show *)"
  - "Bash(claudlobby --json message receipt *)"
  - "Bash(claudlobby --json message wait *)"
  - "Bash(claudlobby --json message send *)"
  - "Bash(claudlobby --json message reply *)"
  - "Bash(claudlobby --json fleet reports submit *)"
  - "Bash(claudlobby --json fleet reports list)"
  - "Bash(claudlobby --json fleet reports list *)"
  - "Bash(claudlobby --json fleet reports ack *)"
  - "Bash(claudlobby --json fleet inbox)"
  - "Bash(claudlobby --json fleet inbox *)"
  - "Bash(claudlobby --json request show *)"
  - "Bash(claudlobby --json workstream list)"
  - "Bash(claudlobby --json workstream show *)"
  - "Bash(claudlobby --json bot status *)"
  - "Bash(claudlobby --json fleet status)"
  - "Bash(claudlobby --json fleet uptime)"
  - "Bash(claudlobby --json fleet uptime *)"
  - "Bash(claudlobby --json fleet utilization)"
  - "Bash(claudlobby --json bot usage *)"
  - "Bash(claudlobby --json bot automation status *)"
  - "Bash(claudlobby --json bot automation pause *)"
  - "Bash(claudlobby --json bot automation resume *)"
  - "Bash(claudlobby --json bot automation record *)"
  - "Bash(claudlobby --json fleet usage)"
  - "Bash(claudlobby --json fleet usage *)"
  - "Bash(claudlobby --json fleet reconcile)"
  - "Bash(claudlobby bot capabilities --help)"
  - "Bash(claudlobby bot show --help)"
  - "Bash(claudlobby project list --help)"
  - "Bash(claudlobby project show --help)"
  - "Bash(claudlobby task permission request --help)"
  - "Bash(claudlobby task permission show --help)"
  - "Bash(claudlobby task permission check --help)"
  - "Bash(claudlobby --json bot capabilities *)"
  - "Bash(claudlobby --json bot show *)"
  - "Bash(claudlobby --json project list)"
  - "Bash(claudlobby --json project show *)"
  - "Bash(claudlobby --json task permission request *)"
  - "Bash(claudlobby --json task permission show *)"
  - "Bash(claudlobby --json task permission check *)"
---

# Fleet operations

A fresh session (a new bot, or `bot restart BOT --fresh`) first receives the configured resume command as its own submission, when the bot's handoff is under a day old, then its authored startup prompt as another; a restart that continues the session receives neither. If the resume Skill is unavailable, requests permission, is refused, or fails to establish restored context, stop and report before following the startup prompt; do not reproduce the Skill another way. Preserve nonfatal repository-scan caveats. A submission is not proof that either step completed.

Before a new mutation, run this granted standalone command once to mint its
request UUID.

```bash
python3 -I -c 'import uuid; print(uuid.uuid4())'
```

Retain that literal UUID with the operation; never reuse a tutorial UUID or mint
a new one to retry the same uncertain effect. A distinct operation gets a fresh
UUID. Do not wrap UUID generation and a mutation in one shell command.

Use this guide for task, assignment, message, and request reads; the admitted
task and assignment lifecycle; and ordinary message send and reply. The
generated bot context selects your fleet and identity; check it with `claudlobby
--json context show`. Discover exact flags with `claudlobby --help` and
`claudlobby <group> <verb> --help`. Command forms, flags and read outputs are in
`.claude/skills/fleet-ops/command-reference.md`; `§X` below means its section X.
Before you run a command that changes something and that these instructions do
not show in full, look it up on that page: its rules in §Rules by command, its
form in its own section. Until then, do not run it.

Run each CLI example as one literal command in its own Bash tool call. Replace
placeholders with recorded IDs or names before running it. Read the returned
JSON directly; use the file reading tool for a file path. Do not pipe a CLI
result through `python`, `head`, or another shell command, and do not wrap it
in `echo`, shell variables, or command substitution. Those additions are not
the granted CLI operation and can trigger a permission prompt.

When you see one of these, read its section in `.claude/skills/fleet-ops/answers.md` before you act on it:

| You see | Until you have read it |
|---|---|
| `attention` reads `overdue`, `orphaned`, `past_due` or `unknown` | The assignment is still open and still yours. |
| `delivery` reads `held`, or a bot is "restarting for an update" | Do not resend, start the bot, escalate, or ask the owner about it. |
| `notification_failed`, `delivery_unknown`, `delivery_failed`, `recording_degraded`, or exit 5 or 11 | It may have arrived, and what is recorded stands. Do not send it again, under this UUID or a new one. |
| a message from `human:NAME` | Answer it with `message reply`. Expect no receipt. |
| a read that comes back empty, `degraded`, `unknown`, or without the value you asked for | It proves nothing: not clear, not idle, not down, not done. |

Read before acting: §Reads. The session, supervision, log and utilization reads
are in §Session and supervision reads. The token-count reads are in §Usage
reads. `bot show`, `bot capabilities` and `config explain` show what was
composed, not what a running session has or enforces.

Only the selected fleet manager may operate another declared bot's supervised
session. Any bot may give itself a fresh session after saving a fresh handoff;
use `/restart` for that sequence, which ends in `bot restart BOT --fresh`.

**For the fleet manager.** The manager can run these. Open the reference before
you run one: on another bot, `bot handoff`, `interrupt`, `compact`, `start`,
`stop` or `restart` (§Bot lifecycle); `fleet start`, `stop`, `restart`,
`reload`, `pulse` or `notify`, and `event list` (§Fleet sweeps and alerts); a
`workstream` change (§Workstreams); `task withdraw`, `reassign`, `move`,
`escalate` or `nudge`, and `assignment reschedule` (§Task lifecycle).
These rules hold without it:
run none of them from memory, retry none whose result is unknown, and take no
submitted control, alert or escalation as proof of its effect.

§Rules by command also has the rules for `bot remove`, `task admit`, `task
assign`, `assignment deliver` and `fleet reports ack`: read them before you run
one. It says too what `task reviews`, `fleet inbox` and `fleet reports list`
prove. Until you have read that, such a read grants, closes and acknowledges
nothing.

To ask for a `merge`, `deploy`, `spend` or `delete` that needs a person's
approval, record a request. A message, an escalation, a comment or a passing
review does not grant permission: §Rules by command. Read it before you act on
an approval, too: an approval covers exact terms only, and it can lapse.

Use the canonical ID returned by a read. A task ID and assignment ID are
different. If a command refuses a historical or wrong-kind reference, follow
its scoped canonical hint; do not treat the old reference as an alias.

Only the fleet manager routes, delivers, or changes its fleet's assignments.

If delivery is unknown, the message may already have been sent. Inspect the
same request and receipt; do not automatically resend or mint another request.

An assignment row is not delivery proof, and delivery is not worker
acceptance. Once you receive an assignment addressed to you, acknowledge that
exact assignment before reporting work: §Task lifecycle.

For a setback, use `assignment block`, `return`, or `fail` with `--reason`,
never an old task ID. `assignment progress` alone may include `--percent
0..100`; reports may carry `--pr URL --pr-role authored|reviewed`, repeatable
`--artifact URL` and `--issue URL`, and `--skill NAME`; a reviewed report names
its verdict's URL with `--artifact`. Check each verb's help. A worker that waits
on something outside its assignment records `assignment block ASSIGNMENT_ID
--reason TEXT`, which keeps the assignment and notifies the manager; about
anything else, it sends the manager a message (`message send`, below).

**Ending it.** `assignment complete` closes the whole task, not just your part
of it. `fail` also ends the task; `return` ends only your assignment and leaves
the task available to route again. Do not complete an implementation while its
review is still pending. Report implementation-ready work with `assignment
progress`; the manager then reassigns that same open task to the reviewer.
The reviewer accepts the new assignment and reports the verdict with
`assignment progress`. After checking the verdict and evidence, the manager
reassigns the same task to itself, accepts that final assignment, and records
`assignment complete`. Only complete once the reviewed outcome is verified.

`complete`, `fail` and `return` also answer `compaction_request`. `requested`
means your context was at about 250k tokens or more and the framework compacts
you once your turn ends: do nothing (`context-management`).

Only your manager or an operator moves a deadline (`assignment reschedule`,
above). If you are waiting on something outside you, put what and until when in
the `block --reason`, which notifies the manager, and keep reporting progress
while you work.

Each mutation needs its own retained request UUID. Reuse the same UUID only to
inspect or reconcile the *same* intended operation; use `claudlobby --json
request show UUID` to inspect its recorded outcome.

When there is no assignment to report against, submit an explicitly unlinked
report to your own fleet manager. It sends a report message and does not
transition a task: §Reports.

For an ordinary message to a declared bot, retain a new request UUID and
inspect its recorded outcome and receiver proof separately: §Messages.

```bash
claudlobby --json message send --to WORKER --text "A concrete question" --request-id UUID
claudlobby --json message reply MESSAGE_ID --text "The requested answer" --request-id REPLY_UUID
```

Reply only to a message addressed to you. The reply goes to the parent's
recorded sender; do not choose another recipient.

A visible marker or assignment row alone is not delivery proof. A missing or
unavailable receipt stays unverified. `message wait MESSAGE_ID --for reply
--timeout SECONDS` is a bounded read, not permission to resend. If `message
send` or `message reply` reports `recording_degraded` or exit 11, it may already
have reached the recipient: inspect its returned transport and alert outcomes,
and never retry it automatically.

Stop on permission, scope, or release errors. Do not substitute raw SQL,
hand-built plane events, shell dispatch helpers, or tmux keystrokes for a
refused CLI operation. Stop at an unsupported operation; do not invent another
way to deliver work.

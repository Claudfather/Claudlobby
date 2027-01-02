# Key commands

The command list moved from the root `CLAUDE.md` ("Key Commands"), which keeps the reboot snapshot and the test setup. Each command's `--help` is the reference.

## Find a team

| Question | Command |
| --- | --- |
| Which fleets are deployed here? | `claudlobby fleet list` |
| Which bots are declared in a fleet? | `claudlobby --fleet F config bots` |
| Which bots will the seed provide? | `claudlobby --seed config bots` |
| Which sessions are ready, absent or unknown? | `claudlobby bot list` |
| Which sessions are ready in one fleet? | `claudlobby --fleet F bot list --running` |

**Breaking change.** Move scripts reading authored rosters from `--fleet F bot list`
to `--fleet F config bots`. For seed reads, use `--seed config bots`.
The JSON command changes from `bot.list` to `config.bots`. Read roster rows
from `data.items` and the fleet name from `data.fleet`. The old `data.context`
object is absent. Check grants and external scripts before upgrading.
Require `data.directory_version == 1` for operational consumers using `--json`.
The published snapshot excludes pending edits and unrelated vault manifests.

Operators see all published fleets even with a default fleet in the environment.
Use an explicit `--fleet` to narrow the list. Generated callers stay in their own
fleet. A ready session does not prove message delivery. Activity uses the latest
heartbeat. An absent session shows `down` even without a heartbeat, or
`restarting` while an update has the bot down and will bring it back.
When a session cannot be observed, exit 6 preserves available
rows and reports the unknown count, even when `--running` hides those rows.
Coverage always counts the whole selected roster.

## Command reference

See [how to review and publish settings](git-render-review.md#publish-settings-on-the-installed-version) for the protected comparison, scripted decisions and recovery.

```bash
# Composition
claudlobby config validate  # check fleet.yaml against library
claudlobby config diff [<FINGERPRINT>]  # current rendered drift, or the pending render
claudlobby update [--json]  # update tested software here, leaving fleet edits pending
claudlobby config apply [--json]  # review local settings on the installed version
claudlobby host update continue --expected-request UUID (--approve REVIEW|--decline REVIEW)  # decide one held settings review
claudlobby host update plan FULL_COMMIT [--inputs published|authored] [--json]  # read-only forecast
claudlobby host update apply [FULL_COMMIT]  # fetch the trusted source and apply one host update
claudlobby host update status  # phase, target, the original operation; progress and health errors as counts
claudlobby host update status --full  # the whole update record, each unit's progress and health error included
claudlobby host update continue  # continue the same request
claudlobby library list  # available building blocks
claudlobby bot create --interactive  # author a bot for a team that has not started yet; this does not start it
claudlobby --fleet <TEAM> bot add --config <FILE>  # plan a bot for a running team; --start REVIEW starts it
claudlobby fleet add --config <FILE>  # plan another team on this computer; --start REVIEW starts it
claudlobby project look <FOLDER>  # whether a team could work on a folder you have, and what would stay behind; reads only
claudlobby project bring-back <PROJECT>  # shows the team's result; with --yes REVIEW it comes as a new folder beside yours
claudlobby project take-latest <PROJECT>  # shows what your newer files change for the team; --yes REVIEW gives them

# Disposable runtime validation (see validating-bot-changes.md)
claudlobby --json canary up  # allocates its own root and starts two offline agents
claudlobby canary up --tokenless-bridge  # start the exempt manager, defer the worker
claudlobby canary up --with-legacy-pulse --slow-manager  # late manager prompt on both starts
claudlobby canary list  # this user's marked fixtures
claudlobby canary crash <ID>  # request one offline worker exit
claudlobby --json canary servers <ID>  # compare private socket and pane identities
claudlobby canary crash <ID> --server  # stop only the offline worker's private tmux server
claudlobby canary tick <ID>  # one sweep through the generated watchdog command
claudlobby canary clear <ID>  # disarm a crash --repeat before the next sweep
claudlobby canary manager <ID> hold-draft     # simulate unsent input on the offline --with-legacy-pulse manager
claudlobby canary manager <ID> discard-draft  # clear only that synthetic draft
claudlobby canary manager <ID> ignore-input   # simulate a legacy pulse manager that cannot take a push
claudlobby canary manager <ID> hide-prompt    # leave that manager blank until accept-input draws its prompt
claudlobby canary manager <ID> accept-input   # resume input on that same offline manager
claudlobby canary down <ID>  # only the ID printed by up or list; up prints this command with the CLI to use

# Operations
claudlobby bot start <bot>  # start a declared bot through the lifecycle owner; one that waits at Claude's first-use screens is started again
claudlobby bot start <bot> --adopt  # checkpoint and resume a ready orphan under supervision
claudlobby fleet start  # enroll and start the selected fleet's bots; on Linux they come up together, also when this command is ended before they are up
claudlobby fleet stop  # each bot finishes its step and stops, the lead last; fleet start brings them back; scheduled jobs go on
claudlobby --json assignment reschedule ASSIGNMENT_ID --expected-by RFC3339|none --reason "…" --request-id UUID  # 7 quiet days past its deadline end an assignment (the task stays open); this moves it
claudlobby fleet reconcile  # audit the fleet's supervision state
claudlobby fleet status  # fleet health dashboard
claudlobby --fleet F fleet pause --reason "…"  # hold the check-in beat until resume (a person or the fleet's manager); no bot is stopped, and other timers keep running (the health check, scheduled briefings, the audit sweep)
claudlobby --fleet F fleet resume  # end the pause; a manager cannot end one that a person set
claudlobby bot leave-alone <bot> --reason "…" [--for 4h]  # nothing restarts or stops this bot before then (72h at most), so that somebody can look at it
claudlobby bot leave-alone <bot> --end  # take that note away
claudlobby bot status <name>  # one bot in detail
claudlobby bot capabilities <name>  # one bot's effective skills, plugins and other equipment
claudlobby bot automation status <name>  # a runner's state; pause, resume and record change it
claudlobby host env tiers [--bot <name>]  # which .env files are read, without their values
claudlobby host job show <job>  # one host job's effective settings
claudlobby host job status  # which timed jobs ran when planned, and which were missed
claudlobby host channels check  # computer-wide channel-plugin approvals; "approve" writes them
claudlobby plane schema  # JSON Schemas of the plane's event envelope and families
claudlobby host doctor [--switches] [--live]  # pre-flight diagnostic; --switches: every switch and its arming line; --live: test the fleet's keys now instead of reading the key check's record
claudlobby host boots  # each start of this computer on record, and whether an orderly shutdown had begun before it
claudlobby host spec  # the host's facts with their sources, and what its OS can enforce; changes nothing
claudlobby host usage-reading record --used 90 --source "usage page" [--read-at TIME] [--resets-at TIME] [--login LABEL]  # write down the weekly-limit figure that you read; every manager's full brief shows it with its age
claudlobby host usage-reading show  # the readings that stand now, with their age
claudlobby host hold set --reason "release night" --by NAME [--minutes N]  # your own shell only: no new heavy run asks the slot and starts until it ends (60 minutes unless named)
claudlobby host hold lift --by NAME  # ends the host hold early; a render hold is another thing
claudlobby host credentials reconcile  # declared vs stored vs equipped credentials
claudlobby --fleet F connector keys list [--bot BOT]  # where each key comes from, its last test and the running bots without it
claudlobby --fleet F connector keys test [NAME]  # test the saved keys now, or one of them, and record the answers
claudlobby --fleet F connector keys set NAME... [--bot BOT]  # ask for keys at your terminal, test them, save them for the team or one bot and offer the restarts; for one key also --stdin or --file PATH; with --window in this computer's browser
claudlobby --fleet F connector keys remove NAME [--bot BOT]  # say what the bots get instead of a key, remove it on your yes and offer the restarts
claudlobby --fleet F connector link github  # give the team a GitHub App of its own: a page in this computer's browser goes to GitHub, where you confirm it, and its key comes straight here; for a team that has one, see how it stands
claudlobby --fleet F connector link github --existing  # give the team a GitHub App that exists: asks for its ID and key file, shows what GitHub says of it, saves on your yes and says the lines for fleet.yaml
claudlobby config validate --runtime  # self-containment audit (--strict, --bot)
claudlobby host supervision reap-orphans --dry-run  # stale supervision units; --apply removes
claudlobby fleet reports list [--since <RFC3339|30m|24h|7d>]  # the fleet's reports, from the plane
claudlobby fleet reports ack --through <ACK_CURSOR> --request-id <UUID>  # explicit report acknowledgement
claudlobby fleet recap [--since <RFC3339|30m|24h|7d>]  # what the team finished, what is blocked and what is open; 7d without --since
claudlobby task list --match "WORDS"  # where did we decide that: the tasks that hold every word in their title, request, reports, questions or reasons, newest task first; answers to questions, comments, delivered instructions, and the reasons of a move or a permission, are not searched
claudlobby fleet uptime  # per-bot uptime, MTBR, restart rate
claudlobby fleet compactions record [--dry-run]  # record new compactions and first calls; --dry-run prints them, records nothing
claudlobby event list  # the fleet's events (rc 3 when the plane cannot answer)
claudlobby event list --host  # the events recorded for this computer, with their text; from your own shell, a bot is refused
claudlobby event list --all-fleets  # every fleet's events, newest first, each with its fleet, also a fleet with no folder here now; from your own shell, a bot is refused
claudlobby event show EVENT_ID  # one event
claudlobby message reply MESSAGE_ID --text TEXT --request-id UUID  # reply to a recorded message
claudlobby message send --to BOT --text TEXT --when-idle 60 --request-id UUID  # bots only: goes in once BOT is free, within 60 minutes (120 without a number); `message reply` and `assignment deliver` take it too
claudlobby message send --to BOT --to BOT --text TEXT --request-id UUID  # bots only: the same text to up to 10 bots of one team, a message of its own for each
claudlobby --fleet F fleet move --system NAME  # only before the first update: move a fleet folder into a system folder
claudlobby workstream list  # the fleet's workstream registry, with titles
claudlobby workstream show ID  # how far a goal is: what waits for a person, then each task with who has it and its pull requests; GitHub is asked whether those are merged, for 10 seconds at most
claudlobby workstream show ID --all  # every ended task too, not only the newest 10
claudlobby project show KEY  # what a project is, then how it stands: what waits for a person, its open goals with their next step, who has each open task and since when, and the last 3 tasks that ended, with the address of a pull request
claudlobby workstream open --plan DIR  # a plan's folder, as /claudna:forge writes it, becomes a goal with one task for each slice; the goal and its slices are shown first, and a yes at the terminal records them
claudlobby --json workstream open --plan DIR --as-shown CODE --request-id UUID  # without a terminal: records what the call without --as-shown and --request-id showed
claudlobby workstream <open|progress|renew|block|unblock|close|prune> ...  # change it; each takes --request-id
claudlobby brief --bot <name> [--json] # one read door over fleet state for a bot; a manager's also says how each bot of the team stands
claudlobby host github link  # link GitHub to this computer itself, for no team, in a browser window on its own screen: you confirm at GitHub and choose your projects there
claudlobby host github link --existing  # the same at a terminal, also over SSH: asks for the ID and the key file of a GitHub App that you made, shows what it reaches and saves on your yes
claudlobby host github list [WORD]  # which of your projects at GitHub this computer reaches now, or only those with WORD in their name
claudlobby host cache warm  # download what the MCP servers start from now; an update and a daily job also do
claudlobby bot move <bot> --to <fleet> # refuses today: Git roster changes are not yet supported

# A manager's acts on one open task (#1481), and the check-in
claudlobby --json task withdraw TASK_ID --reason "…" --request-id UUID  # terminal withdrawal
claudlobby --json task escalate TASK_ID --question "…" --request-id UUID  # non-terminal: ask a human; it waits until answered, taken back or the task ends (at most 10 on a task)
claudlobby --fleet F task question answer QUESTION_ID --text "…"  # a person's answer, at this computer's terminal; the bot that asked is told
claudlobby --fleet F task question show QUESTION_ID  # the question and its answer; `fleet inbox` lists the IDs
claudlobby --fleet F task feedback TASK_ID --text "…"  # a person's comment on a task, also one that has ended; the team's lead is told and decides what comes next
claudlobby --json task question withdraw QUESTION_ID --request-id UUID  # the bot that asked, or the lead, takes it back
claudlobby --json task nudge TASK_ID --reason TEXT --request-id UUID  # record a nudge and notify the fleet manager
claudlobby --json task move TASK_ID --workstream ID --reason TEXT --request-id UUID  # move open work into another open workstream
claudlobby --fleet <F> task recheck --request-id UUID [--dry-run]  # ask the manager about due work
claudlobby --json --fleet F checkin <list|show> [...]  # check-in decisions and outcomes
claudlobby --json --fleet F checkin record --file FILE [--selection-file FILE] --request-id UUID [--dry-run]  # commit before acting
claudlobby checkin selection <verify|focus-refs> FILE  # offline selection checks

# Scaffolding and one-time migrations (see each --help)
claudlobby library create --kind <skill|guardrail>
claudlobby migration <status|workstreams>
claudlobby --fleet F migration workstream-backfill [--apply --request-id UUID]  # once per fleet after the update: each open task with no open workstream gets its own
```

## How a project stands

`project show KEY` begins with what waits for a person. Below such a task stand its ID and the one that an answer takes: the question's or the request's. The rest is at most 5 open goals, 10 open tasks and the 3 that ended last, and a last line counts what is left out and names the command that shows it. GitHub isn't asked, so a pull request is only an address there; `workstream show ID` says whether it is merged.

- **A task** counts for the project recorded on it, else for its goal's. An open task with neither is only counted, whichever project is shown.
- **A goal** that names no project stands in every project that one of its tasks belongs to. "2 of 4 ended" counts all its tasks, also those of another project.
- **When the record can't be read,** what the project is still shows, and one line says why the rest doesn't.

## Leave a bot alone for now

Somebody who looks into why a bot misbehaves needs its session as it is. `bot leave-alone BOT --reason TEXT` asks for that, for 4 hours or for as long as `--for` says, 72 hours at most. Until then `bot restart`, `bot start`, `bot stop` and `bot compact` refuse for this bot, also when it asks itself, and name who asked for the note, why and until when. `fleet restart`, `fleet start`, `fleet stop`, the weekly and the rolling restart and a key change leave it out and say so. Keepalive does not restart it, also when its session is gone, and holds back the reload that it would type. A compaction that the bot asked for before the note and that still waits is not done. If the bot asked for it with `--carry-on`, a line tells it so once its turn is over, and until when it is left alone; if the note is over by then, the compaction is done after all.

The note is for one session. It is over at its end, when somebody takes it away with `--end`, or as soon as the bot has a new session.

It does not hold everything back:

- **A host update restarts the bot** if it runs, as every other one, and the note is over then. `update` and `host update apply` [name each such note](fleet-update-lifecycle.md#notes-an-update-ends) before any bot is stopped.
- **A stop of the whole team on the website stops it too,** and takes the note away.
- **Alerts go on.** When its session is gone or its service is down, the alert says that the bot is left alone and until when.
- **Messages still reach the bot,** and Claude Code still compacts a full conversation by itself.

`fleet status` shows the note, and so does the manager's full brief. The short brief, which a manager with `brief: on_start` in `fleet.yaml` gets at a fresh start and after a compaction, names the bots with a note in one line, and until when. A note can be set by a person, or by the team's manager for a bot of its team. A manager can't change or take away a note that a person set. A note counts until its own end, and never longer than 72 hours from the time of its file.

Only the line that `bot leave-alone` writes is read as a note. Anything else in its place counts as a note that can't be read, for 72 hours from the time of its file, and a person can take it away with `--end`. A note whose reason breaks the rules of `bot leave-alone` also counts as one that can't be read, but only until its own end; with an empty reason, for the 72 hours.

## A team's keys

To replace a key step by step, or to give a computer that was set up again its keys, follow
[Replace a key](runbooks/replace-a-key.md). This section says what each command does.

`connector keys set` and `connector keys remove` change keys at one level: the team's, in the team's `.env`, or with
`--bot BOT` that bot's own, in the `.env` of its folder. They ask at a person's terminal and are refused to a bot. Both say
what would happen, change the file only on your `yes`, and then look at the key each running bot really has. They offer
to restart the bots that still have the old one, and restart only those you name.

- **Where the value comes from.** `set` asks for it, and does not show it as you type or paste it. For one key it can also
  take it from somewhere: `--stdin` from a command, such as your password manager's, whose output you pipe in, and
  `--file PATH` from a file. The questions are still asked at your terminal. One line break at the end is left out, since
  most commands and editors put one there, and nothing else is changed: a value with any other line break, or with a space
  at its start or end, is refused. After a save from a file, that file still has the key, and the command says so. Never
  type a value into the command itself: your shell would keep it, and the command refuses it without repeating it.
- **In a window.** With `--window`, `set` opens a page in this computer's own browser instead of asking in the terminal:
  `connector keys set NAME --window` for one key, or without a name to paste several as YAML, TOML or `.env` lines. The page
  asks for the ten letters that the command shows. It is the same window that the website's app opens: it says where a key is
  sent for the test and which bots restart, and your yes there saves the keys and restarts those bots. Only this computer can
  reach the page. The key goes from the page straight to the command, and stands in no address. The command waits until
  the window has ended: after the save, when you press Not now, with Ctrl-C, or 15 minutes after its last answer. A save that
  has begun is finished. At the end the terminal says what was saved, whether an old key can go, and which bots still run without the new one. Use it at the computer's own screen. When you are signed in from another computer, or on Linux where
  there is no screen, the command says so and changes nothing. The window takes no key that is a file.
- **Keys that are files.** A key whose name ends in `_PATH` has the whole path of a file as its value. For such a name,
  `--file PATH` takes the file itself: `set` tests it, saves a copy of it for this user only, under `state/keys/` in the
  installation, and gives the bots the copy's path. Each save makes a new copy. No older one is changed or deleted, and at
  the end `set` names those that are still there. You can also leave `--file` out and type a path: then the bots read that
  file where it is. When a bot has both isolation and the sandbox on, its shell cannot open the copy, and the summary says
  so. A `_PATH` name that is no key, such as a folder's, takes only a path that you type.
- **Several keys at once.** `set` takes several names, such as a client's ID and its secret. It asks for each value, tests
  them as the bots would have them together, says for each what a yes does, and asks once. All of them are saved in one step,
  or none, and each bot is offered one restart. A name that you give no value for, with Enter, stays as it is. The end says for
  each name what came of it, also when the save fails. When a line for one of the names changes while a question is open,
  nothing is saved.
- **What the summary shows.** Of a key, its last four characters. A value that is no secret, such as a PostHog
  project's number, stands there in full, so that you see what you say yes to. Only a connector that ships with Claudlobby can
  say that of a value. Everything else counts as a key.
- **Values that a key needs.** When a key cannot be tested without another value and its bots have none, `set` asks for that
  one too. Some providers list what a key reaches, as PostHog does its projects. When that settles values that the bots have
  nowhere, `set` takes the only one, or asks you to choose. The summary before the question has them too, with the bots that
  get them. It takes none that a line of a `.env` may set already in a form that it cannot read, and none that a bot with
  another key would get too, and says why. In the second case it names the command that takes the key, and what goes with it,
  for one bot alone.
- **Addresses.** Some values say where a key is sent, such as `HA_URL` for Home Assistant. When one changes, the keys that
  the bots have already go to the new address too. The summary shows that address in full, and names each such key and the
  bots that will send it there. Such a key is sent nowhere new before your `yes`: `set` tests it there right after the
  save, before it offers the restarts. A key that you give in the same command is tested before the question, as always. A
  bot with a key of its own keeps that one, so the summary names that key too. `remove` says the same when a removal
  uncovers another level's address or the provider's usual one. A password in an address, and
  what follows a `?`, are not shown. When nothing says whether a value is an address, the summary says what follows if it is one.
- **Values with a form.** `set` asks again for a value that its provider's test would not take, such as a Snowflake account
  name with a space, and says what the value is. One from `--stdin` or a file is refused for the same reason.
- **For one bot.** A bot's own value wins over the team's, this installation's and this computer's. `set` says which of
  them it will hide, for that bot alone. `remove --bot BOT` gives the bot the nearest of them back.
- **What a removal does.** Before the question, `remove` says what each bot needs the key for, which level and file it goes
  from, what each bot gets instead, and who is told when that does not work. What a bot gets is the value of another level,
  which is tested first, or nothing, and then what stops working. A key that a connector needs can be removed all the same.
  Only the lines for that name go, at that level. When that level has no value, the command says so and what the bots have
  now, and changes nothing. An empty line that hides another level's value can be removed too.
- **What it cannot tell.** Some lines, such as an unquoted `OTHER=your(token)`, stop one shell from reading the rest of the
  file and not another. Where that decides what a bot gets, `remove` names the line and both possibilities, and nothing is
  tested. The old key then has to stay valid until each bot was seen without it and what it has instead is known to work.
- **A team in the installation's own folder.** Its `.env` is also the installation's, which every other team reads. Both
  commands name the bots of other teams that a change reaches. They offer no restart for those: `connector keys list` of
  that team says what each has then.
- **A key that no bot declares.** Its connector may be gone already, so `remove` takes the name all the same. What reads it
  is not known, so every bot counts as one that uses it. When neither its name says that it is a key, as `LINEAR_API_KEY` or
  `GITHUB_PAT` do, nor its form, as a Telegram token's does, nothing is said of deleting it at a provider.
- **What it leaves to you.** A `.env` that is a link, and a line that sets more than this one name, are refused with the
  reason. So are Claude's own sign-in variables: `connector keys list` says which bots use one, and you delete its line
  yourself. A value in fleet.yaml, a Claude settings file or a Telegram channel's folder stays, and the command says which
  bots keep it.
- **When the old key can go.** Whatever still has the old key is a reason to keep it valid at its provider, also where nothing
  declares a use of it. So afterwards both commands look for it, under any name, in:
  - every running bot of every team of this installation. One that could not be seen counts as one that has it, and so does a
    stopped one that uses the key. A bot of this team that has the key and declares no use of it is offered a restart too;
  - every file that those bots start from: each `.env`, `bot.conf` and `.mcp.json`, Claude's settings and account files, the
    files under `secret_files:`, and the folders of the Telegram channels and of the bot that sends the alerts;
  - the files that it finds named in those, in `env:` of fleet.yaml and in the variables of the running bots, by a whole path
    or one that begins in the bot's own folder. Such a file is a private key's, one that a `.` line reads, or one that a
    connector's program is given. Of a folder that is the `.env` in it. Large programs, claudlobby's own files and what a
    settings file denies are left out;
  - this account's settings for a GitHub App, which `host github-app setup` writes;
  - this computer's GitHub sign-in (`gh`), when the old key looks like a GitHub token.

  A private key between its `BEGIN` and `END` lines is known in every such form that `openssl` can open, and without those
  lines in the form that the old one has. For one that `openssl` can't open, as with a passphrase, in OpenSSH's own form or
  saved as bytes (`.der`, `.p12`), the command says that it may be the old key.

  For a key that is a file, `set` looks for the old file in all of these too, by whatever path or link that is named there, and
  for the key in it. That goes for the file that the bots had until now, and for each older copy of the same key. A bot that
  has one of them counts as having its key, also when that file was changed or deleted since: its program may have read it
  before, and only a restart ends that. When the new file has the same key in it as the one before, `set` says that. `remove`
  takes only the path away, and says nothing of the file or its key.

  For each place that has it, the command names the place, what to do there, and to keep the old key. It says the same when
  what the bots have instead is not known to work, or changed after it was tested. A bot that a file may give the old key at
  each start is named with that file, which has to change first. When it does not find the key, it says where it looked, with
  each file that it found named in another one and looked in, names what it could not look at, and says that you can delete the
  key at its provider if nothing else uses it. So a file that is not in that list was not looked in. It only reads: it runs
  no line of a file, and a line of a `.env` whose text does not tell which file it reads is one of the places that it could
  not look at. So is a text that has the name of the old file in a path that leads to no file from here. Of a file in a folder
  that is closed to this account it names the folder, and nothing else of the text.
- **Where it does not look.** In other programs and other computers, and in the files where a program keeps a sign-in of its
  own, such as `~/.netrc`; in what a shell reads by itself, such as `~/.zshenv`; in the files that a named file names in turn;
  in a change of fleet.yaml that is not applied yet; and inside an encoded text, such as base64, UTF-16 or a private key in a
  web address. It also cannot see what a settings file gave a connector before that file was changed, until its bot restarts.
  If the key is in use in such a place, replace it there before you delete it.

With `--json`, both put these in `data`, also when you change nothing or the save fails. After Ctrl-C it can be empty. No
field has any part of a value.

| Field | What it has |
| --- | --- |
| `fleet`, `level`, `bot`, `file` | The team's name, `fleet` or `bot`, the bot's name or null, and the `.env` |
| `left_out[]` | The names that `set` was given no value for, or took none for |
| `keys[].key`; `saved`, or for `remove` `removed` | The key's name, and whether this command changed it |
| `keys[].already_saved` | Only of `set`: whether the file had this value already, so that nothing was written |
| `keys[].instead[]` | Only of `remove`: for each `bot` the `level` it gets a value from (null when that cannot be told), whether that is `set` (null when it cannot be told, with the `problem`), and the key it has `in_its_place` |
| `keys[].test[]`, `untested` | What the provider answered for this key and for each one tested with it, or why it could not be tested |
| `keys[].bots[]` | How each bot that uses the key stands at the end: what it `reads` when it starts, what it `runs_with`, whether it `may_use_the_old_one`, whether it is `stopping` and was `restarted`, and the `problem` its restart reported |
| `keys[].keep_the_old_one` | The reasons to keep the old key, an empty list when it was not found, or null when there was no other key or it was not looked for |
| `keys[].older_files[]` | The older files of a key that is a file, as far as they are still there. For `remove` it is always empty |
| `keys[].not_looked_in`, `gaps` | What could not be looked in, and what was not recorded or not sent |

`connector keys list` reads only: it asks no provider and changes nothing. It has one block per key and place, by name.
Two bots for which it differs have a block each. It says:

- **Where the value comes from.** The least specific place first: this computer, this installation, the team, the
  bot's own `.env`, `env:` or `secret_files:` in fleet.yaml, the folder of the bot's Telegram channel, or a Claude
  settings file. For a key that nothing sets, it gives the command that sets it. For an empty line that a bot has for
  itself, it says what the bot gets once that line is gone. A line above the key that keeps a bot's shell from reading it
  is named, with what repairs it, but for the value behind such an empty line only once the empty one is gone. An empty
  line that the shell does not reach has to go before that repair, which would let it take the key away.
- **The value.** Its last four characters, only in a person's own terminal and only for a value of 12 characters or
  more. A pipe, `--json` and a bot get "set".
- **The last test.** What the last recorded test answered, and when. "Never tested" and "nothing tests this value" are two
  different answers. A value without a test of its own, such as an address, shows the answer of the key that it is tested
  with, and names that key. An answer that was recorded while the value came from another place, or while there was none,
  does not count. For a value without a test of its own, the place that counts is that of the key it is tested with. A
  value that was edited in the same file since the test looks the same here, so compare the time.
- **The bots.** Which bots use the key. Of those, which ones run with another value or without it, each with its restart
  command. A bot that is stopped, is stopping or could not be seen is named as that. Where one of two keys is enough, a bot
  that has the other one is said not to need this one.

- **How the bots sign in to GitHub.** Whose login their `gh` and `git` have: this computer's sign-in, the team's GitHub App
  or a key by its name, and where an owner of repositories has another one, that too. A GitHub server is a login beside
  the two and is named with its own. Bots with the same logins share a line. "What this computer has for it" is said of
  `git` where the settings leave it to the computer, which may use a key for SSH.

The sign-ins of GitHub and Claude come last, with the command or the step that signs in again. When Claude refused a bot,
the block says whether it was this sign-in, the one that the bot started with, or not known: then it names the file that
was saved since. When the refused session was not seen, a `.env` that was deleted since it started goes unnoticed.

When a key that a bot needs is not set, or a key's last test failed, the last line is the address of [the page with the
steps](runbooks/replace-a-key.md).

A bot that asks sees no part of a value, and for what only a person may do it reads that a person does it.

`message send --when-idle [MINUTES]` and `message reply --when-idle [MINUTES]` are for bots. When the other bot is free, the
message goes in at once. Otherwise the command returns with `delivery=held`, `held_for=idle`, `held_until` and
`waiting_before`, and the framework types the message once the bot is between turns with an empty input box. It goes in once,
behind older messages that wait for the same bot. While a menu, typed text, a usage limit or a restart has the bot, it goes on
waiting. A message without the option goes in before it. The same command with the same request UUID says how the message
stands and sends nothing; `message receipt` and `request show` say it under `waiting`. When the time is over, or the bot is
stopped on purpose, nothing is typed and the sender gets a message that says why. A sender whose input box holds text, whose
screen cannot be read, or whose session is down, is tried again once a minute for a day. Until the message is in or has ended, its text lies in
`state/waiting-messages/<team>/<bot>/`, which only the user that runs the bots can read. keepalive's every-minute job of the
other bot's team does all this: while that job does not run, the message waits, past its time too. The option is refused when
nothing could deliver the message later: the bot is stopped, keepalive does not look at it, or the team keeps no message texts.

A bot may give `message send` more than one `--to`, up to 10, for bots of one team. A name without a team belongs to the
sender's own team. All names are checked before the first send: with one that is wrong, named twice or of another team, nobody
gets the message. Then each bot gets an ordinary message of its own, one after the other, and one that can't take it does not
stop the others. In the answer, `data.recipients` has the request ID, the message ID and the `delivery` of each, and
`data.counts` how many stand how. `request show` with the UUID of the command shows the same later. The exit is 0 when every
message is received or held. After 90 seconds no further send begins: those left read `not_started`, with exit 8 unless another
message failed or is unknown (5) or a recording is missing (11). The same command with the same request UUID goes on with those
that were never tried, with `--retry-uncertain` it also tries those whose send failed, and nobody gets the message twice.
With `--when-idle` each message waits for its own bot.

`assignment deliver ASSIGNMENT_ID --when-idle [MINUTES]` lets the instructions of an assignment wait in the same way, in one
line with the messages for that bot. They go in only while the assignment is still that bot's. So the wait also ends when the
assignment ends or goes to another bot, and when its deadline passes; a deadline that is moved in time moves that end with it.
Newer instructions for the same assignment, with the option or without it, take the place of those that wait, and the answer
names them under `replaces`. This is also so when the newer ones then don't go in: the bot has neither, and the failed answer
says that you deliver the newer ones again. While they wait, `instructions_state` reads `waits`. When the deadline has passed
already, the option is refused.

When another bot leads the team by the time the wait is over, a message still goes to the bot it names, and instructions still
go in while their assignment is that bot's. The bot that led before can't give new ones, nor repeat the command of those that
wait; `request show` tells how they stand.

When a bot takes over a task that another assignment held before, the first `assignment deliver` of the new assignment brings
it the task's history too. It stands under your words, under a heading that says that it comes from the record: the title,
the first request, the reason of the hand-over when one is recorded, and what earlier holders reported, the newest first,
each with its time, its bot, its kind and its links. It holds only what was on record before the new assignment, and only
what `task show` and `fleet reports list` show. A quote sign inside a recorded text is written as '. It is at most 2,000
characters long: a request over 700 characters and a report over 400 are cut, a web link is whole or left out, any other link
is left out, and the oldest reports are left out first. Its last line counts the reports and links that are missing and names
the command that shows the task.

Your words are never cut for it. Where they leave no room, one line with that command goes along, or nothing when even that
does not fit; and when the history can't be read, the instructions go in with one line that says so. One more line of the
answer says how much went along, and `--json` has the same under `history`. Later deliveries of the same assignment bring none,
unless nothing was typed before. A repeat with the same request UUID sends the text as it was first recorded.

The lead can send vault notes along. `assignment deliver ... --notes "two to four words"` searches the vault set for the
lead's bot with `claudron lookup` and puts the title and date of at most three notes under the instructions, under a line
that says that they are material to look up, not instructions; no text of a note goes along. The date is the note's
`updated`, else `created`. With `--show-notes` in place of `--text` or `--file`, the command only shows those lines: nothing
is recorded or sent, and no request ID is needed. A delivery goes out without the lines when there is no vault or no
Claudron, when the search finds nothing, fails or takes more than ten seconds, and when the instructions leave no room; one
line of the answer says which, and `--json` has it under `notes`. Without `--notes` nothing is searched. A repeat with the
same request UUID and the same words sends what was first recorded. Where a team keeps no message texts, it searches again
and sends only the very same lines, else nothing.

After the delivery, `assignment deliver` looks at the bot's own checkouts of the task's repository, directly under its
`projects/` folder. When nothing was fetched into any of them for three days or more, one more line names the newest, the branch
it stands on and the days, and `--json` has the same under `checkout`: the work may begin on old code. The bot is told nothing
new, nothing is fetched, and the delivery stays as it is. The look reads small files of git and no network, so it doesn't know
how much is missing. A fetch that failed, or that brought one branch only, counts as a fetch too. When the task names no
repository, when the age of a checkout can't be told, or when there are very many folders, there is no line.

`connector link github --existing` saves the three values of a GitHub App together, also when no bot uses them yet. It asks at
a person's terminal for the App ID and the path of its `.pem`, and GitHub says the rest: [GitHub App
setup](runbooks/github-app-setup.md#step-3--link-the-app-to-a-team). When bots of the team sign in as that App already, the new
values are tested for them and the restarts are offered, as with `set`.

Without `--existing` a page in the browser of this computer has GitHub make the App. It needs a screen here, and is refused over
SSH. The page asks for the code that the terminal shows, then goes to GitHub, where you confirm the App, and comes back. This
computer fetches the App's key and saves it at once, for GitHub gives it only that time. Choose the App's repositories at GitHub,
and the page sees it, saves where the App is and restarts the bots that use the team's App without a further question. The
command waits for all that, and for up to an hour while the page is at GitHub. Ctrl-C ends it, and a save that has begun is
finished. Run it again to go on where it broke off. A team that has an App on an account gets no second one.

`connector keys test` is the same check as `host credentials check`, with the same record and messages. With a name it
tests that key, and each key whose test uses that value. When a bot has neither the key nor the one that can take its
place, there is one answer for both. It exits with 4 when a key fails or is missing, and with 0 for a value that nothing tests.
It does not read Claude settings files, so a bot that has the key from one is named as not tested. A key that a bot has only
from there counts as missing, as in the hourly check. With `--json` it has the data of `host credentials check`; which bots
were not tested, and why, is in the text only.

With `--json`, `connector keys list` puts these in `data`. No field has a value, a part of one or its length.

| Field | What it has |
| --- | --- |
| `keys[].key`, `used_for` | The key's name, and what declares it |
| `keys[].level` | `host`, `root`, `fleet`, `bot`, `env`, `secret_files`, `channel` or `settings`; empty when nothing sets it |
| `keys[].file` | The file with the value or with the empty line, or null |
| `keys[].set` | Whether there is a value; null when that cannot be told |
| `keys[].problem` | Why the bots do not get this value when they start, or why it is not known, which also leaves `restart` null. Null when neither is so |
| `keys[].test` | Null without a value. `state` is `works`, `failing`, `unverified`, `never_tested`, `not_checked` or `not_known`; beside it are `result`, `detail`, `at`, `tested_with`, the key whose test uses this value, and `bots`, the ones that this is the answer for, or null when it is the answer for each |
| `keys[].bots[]` | `bot`; `runs_with`: `current`, `another`, `none`, `not_running` or `not_known`, as always for `channel` and `settings`; `stopping`; `restart`, the command that gives it the value, or null; `instead`, the key that it has in the place of this one, or null |
| `sign_ins[]` | `service` (`github` or `claude`), `level` (`computer` or `account`, or the place of the variable in `key`), `file`, `problem` and `test` as for a key, `to_sign_in`, and `bots` as for a key but for `instead`. For a sign-in that is no variable `runs_with` is null, or `another` when Claude's session has a variable that it signs in with before the account; `restart` is null then too, because whether the account is signed in is not known |
| `sign_ins[].refused[]` | Each `bot` that Claude refused, `since` when, or null, and which `sign_in` that was: the `current` one, `another` or `not_known`. For `not_known`, `saved` is the newest file saved since that session started, or null when its start is not known |
| `github_logins[]` | For each `bot` its `gh` and `git`, each with `login` (`computer`, `app` or `key`), `key`, the name of that key or null, and `owners`, the same two for each owner with another login; and `servers`, the login of each GitHub server it has |
| `unread[]` | Each `bot` and `tool` whose keys are not listed, because the tool cannot be read, and the `problem` |
| `record_unusable` | Why the last tests cannot be read, or null |

## GitHub for this computer

`host github` links GitHub to the computer itself. That is apart from a team's own link (`connector link github`), and no bot is
given it. It needs no team, so you can link GitHub first and see your projects before you start one. For now it only lists them:
no project is copied to this computer, and nothing is sent to one.

At the computer's own screen, run `claudlobby host github link`. A window opens in the browser and asks for the code that the
terminal shows, and for the name of the account that has your projects. It goes to GitHub with everything filled in. You confirm
there, come back, and choose your projects at GitHub. GitHub calls this link an App. Its key goes from GitHub to this computer
by itself, so there is none to copy. You need to be the owner of that account, or one of the organization's owners.

Over SSH, or with no browser, make the App by hand. At GitHub, under the settings of the account that has your projects, make a
new App: no webhook, only for that account, and one permission, "Contents: Read and write". GitHub adds "Metadata: Read-only"
itself. Generate a private key there, install the App and choose its projects. Then run
`claudlobby host github link --existing` in your own terminal. It asks for the App ID and the path of the key file, and shows the
App and its projects before it asks for your yes.

- **What it may do** is what you gave it at GitHub: read and write the content of the projects you chose, their main branch too
  unless GitHub protects it. It can't open pull requests or issues, or change a project's settings. The window asks for nothing
  else, but for the files of GitHub Actions if you tick that under "More".
- **Where the key is:** in a file under the installation's `state/keys/.github/`, one for each account at GitHub. If you
  downloaded the key yourself, delete that file when you don't need it any more.
- **Other projects, or none:** choose them on the App's page at GitHub. `list` asks GitHub each time, so it always has your last
  choice.
- **Projects in two accounts,** such as your own and an organization's: link one App for each.
- **Another App for the same account:** run `link` again. The new one takes the place of what was saved for that account. The
  App from before stays at GitHub until you delete it there.
- **A new key for the same App:** generate it on the App's page at GitHub and give it to `link --existing`.
- **A link that GitHub doesn't know any more,** as when its App was deleted there: run `link` again. The window shows such a
  link first, and one that still needs something from you at GitHub, such as the choice of projects.
- **To end it,** delete the App at GitHub, then the account's file in that folder. Its name is the account's number at GitHub,
  `id` in `list --json`.

With `--json`, `list` puts this in `data`:

| Field | What it has |
| --- | --- |
| `accounts[]` | One for each linked account. An empty list when GitHub isn't linked |
| `accounts[].state` | `linked`; `waits` for you at GitHub, to choose projects or, when it is `suspended`, to lift that; or `not_told`, with the reason in `why` and what to do in `hint` |
| `accounts[].id`, `name`, `page` | GitHub's number for the account and its name, and the page where its projects are chosen. The last two can be null when it is not told |
| `accounts[].why`, `hint` | Null unless the link is `not_told`. Even then `hint` can be null |
| `accounts[].all_projects`, `projects`, `lacks[]` | Whether the App is on all projects of the account, later ones too, how many it reaches now, and each permission that it lacks |
| `projects[]` | At most 100, and as many as fit in 30 KiB, the ones that somebody last pushed to first: `id`, `name`, `main_branch` (null when its name has a character that this computer doesn't take), `private`, `archived` and `size_kb` |
| `total` | How many projects there are, or how many with WORD in their name |

`link --json` has the same fields for the account it was run for, and `saved`.

## Preview a managed update

From an operator shell on the installation, use the full reviewed Git commit.

```bash
claudlobby host update plan "$REV" --inputs published
claudlobby host update plan "$REV" --inputs authored --json
```

The forecast covers this installation. It never fetches, renders, starts or
stops a service, or records an update. It compares each published fleet and
project declaration with its authored file. `published` means you want pending
edits excluded. `authored` means you want them considered. Omitting `--inputs`
leaves the choice open. These options only describe what you want to preview.
On a managed host whose installed launcher supports `claudlobby update --help`,
use `claudlobby update` to change software and `claudlobby config apply` to
review settings. Migrate scripts that used a new `host update apply` for both.
After the first team is published that spelling requires clean declarations. It
takes a later version with the texts, defaults and jobs that version changes.
Earlier launchers keep their earlier behavior.
See [managed Git delivery](fleet-update-lifecycle.md#managed-git-delivery)
for release selection, job verification and recovery.

**Expect exit 6 even with a useful forecast.** The current publication cannot
prove how overlays, environment references and framework defaults affect the
result. This command grants no consent and supplies no plan ID. Local ancestry
and a dependency lock comparison cannot establish remote provenance. Unit
counts estimate the current scope. On Linux, look for an active, enrolled
service. On macOS, an enabled, loaded launcher can already have exited while
its session continues. Both are possible resume candidates. A valid stop
record with absent enrollment confirms intent. Session shutdown, readiness
and successful resumption remain unverified.

For scripts, read `plan_version` 1 and `blockers` in the JSON object. Look for
`scope` equal to `current_only` before using `fleets` or `services`. A changed
observation or unavailable read gate leaves those fields absent. The updater
allows eight seconds for inspection, including up to two seconds for a changing
catalog to settle. Allow extra time for launcher startup and output. Treat a
missing reply as unavailable. A retry counts the first inventory toward its
wait. If the catalog is still changing when that settle time ends, the blocker
is `observation_changed`; if the inspection's own time runs out first, the
inspection is reported unavailable.
Retry once evidence is stable. An open request calls for
`claudlobby host update status` on the same installation. That command stays
available independently of the application. An older updater that rejects
`plan` cannot provide this preview.

## Known hosts

Run `claudlobby host list` or `claudlobby host list --json` on the account
you work from. The list always includes `local`, even on a workstation with
no fleet. It reads aliases offline. A configured name says nothing about
reachability or approval.

Add an optional entry in `~/.config/claudlobby/hosts.yaml` on this account.

```yaml
external_hosts:
  mini: {ssh: team-mini}
```

Use `mini: {}` when the SSH alias is also `mini`. The only optional fields
are `ssh` (one SSH alias or DNS name) and `cli` (an absolute path to the
stable launcher, for example `/opt/team/bin/claudlobby`). Keep SSH settings
in the SSH client. Changes here take effect on the next read.

To share a name, add `external_hosts: [mini]` under
[`fleet`](fleet-yaml-schema.md#fleetexternal_hosts) in the manifest. After
the usual managed update, `claudlobby --fleet engineering host list` shows
`local` and the references published by that fleet. Each operator supplies
their own route. References have no effect on startup, services, jobs,
membership or permissions.

## Inspect a remote installation

First verify that ordinary SSH works and trusts the intended host. Run
`claudlobby host add mini` in a terminal. Check the SSH route, installation
identity, destination account, launcher and supported operations before
typing `yes`. Use `--ssh team-mini` for another SSH alias, or
`--cli /opt/team/bin/claudlobby` if the stable launcher is absent from the
noninteractive PATH. Adding or changing a route rewrites the account YAML.
Review an existing entry again after any route or identity change.

```bash
claudlobby --host mini fleet list
claudlobby --host mini bot list
claudlobby --host mini --fleet support bot list --running --json
```

The alias selects one installation, whose launcher supplies its own data root.
The workstation needs the CLI and SSH access. No remote roster is copied.
A missing or incompatible destination fails the command. There is no fallback
to another machine. Omit `--host` or use `--host local` to inspect this machine.

### Diagnose a refused read

If `host list` shows `mini` as `configured` but the read fails, check the
reason before changing the route. An error can arrive before the destination
verifies the installation or account.

| Read result | Next check |
|---|---|
| Unknown host or fleet (3) | Check the alias in `claudlobby host list`. For a missing fleet, check the published names with `claudlobby --host mini fleet list`. |
| Missing approval or changed binding (4) | Verify the route, operator account and installation. Keep the original route for outstanding requests. Use `claudlobby host add mini` for an interactive review. |
| Incomplete inventory (6) | Keep the verified rows and the unknown count. Repeat the same read. No new approval is needed for a partial result. |
| No usable reply (6) | Check SSH access and the noninteractive launcher path. Exit 255 alone cannot establish why SSH failed. A truncated reply leaves inventory unknown. |
| `release_mismatch` (7) | Check the installed stable launcher and its operator stdio support. An older executable on PATH may lack it. If the correct launcher exists elsewhere, review it with `claudlobby host add mini --cli /opt/team/bin/claudlobby`. |
| Timeout (8) | Check reachability before repeating the read. For an uncertain send, use [request recovery](#send-a-message-and-recover-it). |

### Speed up repeated reads over SSH

An agent running the operator CLI can reuse an SSH connection between tasks.
Each command starts the remote CLI and reads current state. The connection
closes after three minutes of inactivity, measured from when the last active
command finishes.

For the example above, add these three settings inside the existing
`Host team-mini` entry in `~/.ssh/config`, before any matching defaults.
Keep `~/.ssh` private to your account. Use a distinct socket prefix for
each alias.

```sshconfig
    ControlMaster auto
    ControlPath ~/.ssh/team-mini-%C
    ControlPersist 3m
```

Run `claudlobby --host mini bot list`, then `ssh -O check team-mini` to
check for a live master. Configuration alone cannot establish that a read used it. The [OpenSSH settings](https://man.openbsd.org/ssh_config.5#ControlMaster)
apply to every command using that alias, including sends. If you need fresh
authentication for each command, leave sharing off. Before changing the
destination or account, let the connection expire or close it with
`ssh -O exit team-mini` once other commands finish.

## Send a message and recover it

Choose one installation and one running recipient. For a new route, review
`claudlobby host add mini` in a terminal before the first remote read.

```bash
claudlobby host list
claudlobby --host mini fleet list
claudlobby --host mini --fleet support bot list --running
```

Save a fresh UUID for this intent in your own records before sending. Keep
the host, fleet and recipient with it. Replace `UUID` below with that value.
**With `--request-id`, the command can send immediately, even in a terminal.**
Check the destination and file first. Send once, then inspect the independent
receiver evidence.

```bash
claudlobby --host mini --fleet support message send --to lead --file ./note.txt --request-id UUID
claudlobby --host mini --fleet support request show UUID --json
```

If the reply or output stream fails, run `claudlobby request pending` on the
initiating account without selectors. Use the listed inspection command.
Even if the pointer is gone, use the original UUID and destination with
`request show`. An empty list cannot establish delivery. Never issue a
replacement send to find out what happened.

Omit `--host mini` for a local send. Remote sends require an explicit fleet.
The initiating client reads the file. Only its text travels to the selected
installation. For interactive confirmation, omit `--request-id`. Check the
sender, host identity and recipient, then type `yes` to allocate a request ID.
Automation, including agents in a terminal, must supply a stable, lowercase
hyphenated UUID for each intent. A repeat of a pending ID requires an existing matching receipt.
An operator cannot use `--retry-uncertain` for a new attempt. Generated bots still need
an explicit ID and can only use local operations.

**Delivery policy change.** Operator sends require a private recovery reference
on the initiating account and a durable request reservation at the destination.
A storage failure before reservation prevents transport. A later failure can
leave delivery unknown. An attempted transmission alone is insufficient proof.

In text mode, a successful remote send prints a verification command.
Use the full request UUID. `message receipt` uses a local message ID.

| Evidence from `request show` | What it establishes |
|---|---|
| `recording=committed` and `proof=committed` | Recording and independent proof of that record. In JSON these fields are `data.message.recording` and `data.message.recording_proof`. |
| `transport=submitted` | The transport accepted a submission. Receipt can still be unknown. |
| `receipt=received` and `integrity=delivered` | Receiver evidence. Check `data.message.confirmed` is true in JSON and verify recording proof separately. |

Local recovery uses the original installation launcher. The pending list stores
no body or delivery history. Inspecting the original never resends. The
reference is retired after verified success reaches the output stream. A
confirmed refusal for an unpublished bot clears only a new reference. During
a Plane outage, retained recording and transport facts can still be available.
Check the separate recording proof and receiver verdict before assuming delivery. For
another distinct send to a recipient with an unresolved reference, provide
a new explicit UUID. Avoid automatic retries on a missing reply.

If an alias has changed, restore its original SSH route, account and stable
launcher, then run `host add` again and verify the original identity. Never
redirect an unresolved request to a replacement installation. If recovery
is impossible, run `claudlobby request pending --dismiss REF` with the full
reference shown in the list. Confirm the original identity and timestamp.
Dismissal removes only this account’s pointer. The outcome remains unknown.

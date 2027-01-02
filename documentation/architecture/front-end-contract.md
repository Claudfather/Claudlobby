# Front-end contract

What a browser may ask a computer, and what comes back, with an example of every answer. Build a
screen on the examples first and connect it later. Claudlobby answers and serves no page; the website
owns every screen and needs only what is here.

The one exception is [the window that takes a key](#the-window-that-takes-a-key). The computer serves that itself, and the
website only opens it.

- **The examples:** [`tests/fixtures/front_end_contract/`](../../tests/fixtures/front_end_contract/), one JSON file for each thing you can ask.
- **What keeps them true:** [`tests/test_front_end_contract.py`](../../tests/test_front_end_contract.py) asks the real handlers and fails when an answer stops matching its example.
- **Getting a session:** connecting, renewing and signing out are in [Connected read sessions](owner-connected-read.md) and are not repeated here.
- **Over the website's page:** a device that isn't on Tailscale gets a session that can do less. It has the reads `overview`, `fleets`, `waiting`, `keys`, `connectors`, `jobs`, `finished`, `presence`, `tasks`, one task, `channel`, `inventory`, `org` and `equipment`, and the steps of a message and of an answer to a question. Everything else answers 403, setup too, and it is over 12 hours after its sign-in ([what it may do](owner-connected-read.md#a-session-for-a-connection-over-the-websites-page)). Such a screen doesn't offer the rest.

## Read an example

```json
{
  "door": "what to ask",
  "about": "what it is for",
  "command_line": "the command that gives the same answer, or the nearest one",
  "guesses": {"answer.data.bots[].presence": "why this is worked out and not a record"},
  "cases": {
    "a-team-at-work": {
      "about": "what this case shows",
      "world": "which test setup gave it",
      "request": "GET /api/owner/connected/read/presence?fleet=web-app",
      "status": 200,
      "answer": {}
    }
  }
}
```

- `answer` is the whole body the handler sent. For a body that isn't JSON, `text` holds it and `type` says what it is.
- `cut` says what was left out of a long answer, after the test checked it. Nothing else is shortened.
- `by_hand` marks a case no handler can give, such as a computer that is off, and says why.
- `texts` holds the words of a file that a hash in the case is of, because a hash is only counted (see below).
- A run has `cards` (the questions the computer put to the person) and then `answer` or `refused`. An update has `exit`, its command's exit code.
- The clock in the examples says 2027-01-15 08:00 UTC. Sam, the web-app team and its work are invented.

**What the test compares.** Every value, exactly, but for these:

- `remediation`, `msg`, `pid` and the counts of the computer's own records (`latest_seq`, `ingest_seq`, `last_ingest_seq`) only have to be there, and so do the times and progress in `query_diagnostic`. Expect other values.
- Ids and hashes that are new each time are counted instead (`…0001`, `…0002`), wherever they stand, and the same one in one setup is the same thing. The test sees when an id changes its form or stops matching another, not that it is a different id. One of a single repeated digit (`aaaa…`) is the test's own and stands as it is.
- The test's folders and names, a page's `next_cursor` and the search markers are replaced by plain ones.
- Only what has an example is compared. A new road, or an answer no example shows, can change without the test failing.

**What the test stages.** The handlers are real. Some of what they look at is not: whether a bot's terminal is
up, what Claude's own sign-in says, the proof that a terminal got a message, what became of some answers, a slow read, the older guided
setup's launch and the wait it causes, the card that installs Claude, whether work is open in a project, whether
Tailscale's route and the system tools are as an update needs them, and the installer's records and its start of the work. In the test nobody finishes a team's start by itself, though
a real computer does. In `no-answer-after-it-started` the test breaks the answer after the message arrived. In the
runs a stand-in for the page takes the cards and answers them; only `every-frame-of-a-yes` and `every-frame-of-a-no` go through the real
channel, and there the test sends the last line. An update's `expected_uid` is always shown as 1000. Whether the
computer's recorder runs is staged too, and `setup/requests` reads its waiting approvals from a second test computer.
In the setup cases that can't be read, the test damages the computer's real file. In `runs/computer` the short-lived
listener that hands out the two codes is a stand-in. In `setup/root` the whole computer is one: its accounts, packages,
services and Tailscale are invented, and only the step that looks at them is real. In `reads/connectors` the team crew and
its catalog of five services are invented, and the process that lists them does its work inside the test.

## The cases every screen needs

| Case | Example |
| --- | --- |
| Nothing yet | `no-team-yet` and `a-team-with-no-work-yet` in `reads/*`; `a-new-computer` in `setup/state` |
| The computer doesn't answer | `the-computer-does-not-answer` in `reads/refusals`, `actions/message` and `setup/state`; `offline` and `failed` in `runs/check` |
| The computer answers but can't read its records | `the-records-are-slow` and `the-records-cannot-be-read` in `reads/refusals`; `the-team-list-cannot-be-read` and `the-last-start-cannot-be-read` in `setup/state`; `a-team-it-cannot-read-in-full` in `reads/waiting`, `reads/finished` and `setup/requests` |
| A message nobody can account for | `unknown` and `no-answer-after-it-started` in `actions/message`; `unknown` in `actions/answer` |
| A failed task | `failed` in `reads/task`; the "Publish the site" card in `reads/tasks`; `what-failed` in `reads/finished` |
| What got done today | `since-midnight` in `reads/finished`; `nothing-finished-yet` when there is nothing |
| A bot Claude has signed out | `a-bot-signed-out-of-claude` in `reads/presence` |
| A bot that finishes its step and then stops | `a-bot-that-is-stopping` in `reads/presence` |
| A bot whose waiting stop can't be read | `a-bot-whose-stop-cannot-be-read` in `reads/presence` |
| A bot or a team stopped on purpose | `a-team-stopped-on-purpose` in `reads/presence` |
| A bot or a team that isn't running and wasn't stopped | the reviewer in `a-team-at-work`, and `a-team-that-crashed`, in `reads/presence`; `a-team-with-a-bot-that-is-down` and `a-team-that-stopped` in `setup/state` |
| A waiting question | `a-team-at-work` in `reads/waiting`; `question` in `reads/task`; "List the shop's opening hours" in `reads/tasks` |
| A question somebody answered | `what-a-person-answered` in `reads/channel`; `an-answer-that-waits` in `reads/task`; `already-answered` in `actions/answer` |
| A question nobody can answer now | `a-team-that-keeps-no-words-is-stopped` in `reads/waiting`; `not-proven` and `start-the-team-first` in `actions/answer` |
| A waiting approval | `a-team-at-work` in `reads/waiting`; `two-wait` in `setup/requests`; `approval` in `reads/task`; the card in `runs/answer` |
| A key that doesn't work, or a job that failed | `one-key-that-two-teams-use` in `reads/keys`; `jobs-that-failed` in `reads/jobs` |
| A team's keys, also those that work | `others` in `one-key-that-two-teams-use` and `every-key-works` in `reads/keys` |
| Whether the keys and the jobs are well can't be told | `one-key-that-two-teams-use` (`unsure`), `a-check-that-is-off` and `a-team-it-cannot-read-in-full` in `reads/keys`; `it-cannot-tell` in `reads/jobs` |
| A team's connectors and keys as they are now, and what it could add | `a-team-whose-keys-work`, `a-key-with-an-open-problem`, `a-bot-that-runs-with-another-value` and `github-in-use` in `reads/connectors` |
| A team's connectors can't be told, or not all of them | `it-cannot-tell` and `a-key-of-no-connector` (`cannot_tell`) in `reads/connectors` |

Four rules follow from them:

1. **No answer is not an empty answer.** Keep the last answer on screen with its time. Never turn silence into "no tasks" or "stopped".
2. **"Unknown" is never "failed".** Offer another look, never an automatic second send.
3. **A yes, the bot hearing it, and the work being done are three facts.** `answered` is the first, `notified` the second, the task's own state the third.
4. **Bots' words are only ever text.** Bodies, titles, reports, `lead_words`, review text and search pieces can hold anything. Never put them in a page as HTML.

## Reads

`GET /api/owner/connected/read/NAME`, with the session's token. Reads change nothing. Each has 15
seconds, 10 of them for the records, and 8 run at once on a computer; the ninth gets a 503.
`fleet` left out, empty or `all` means the whole computer, except where the table says otherwise. A `limit`
out of range becomes the nearest one allowed. The website's road to a computer is stricter: a value has at most
8,192 characters, `limit` and `stream`'s `cursor` are plain digits, 16 at most and with no zero in front, and
`once` is 0 or 1. Over SSH it carries a read's answer up to 2 MiB.

| Read | Takes | Limits | The same on the command line |
| --- | --- | --- | --- |
| `summary` | nothing | counts nothing: `counts` is null | none; `plane status --json` comes nearest, with counts |
| `overview` | nothing | one row for each team; 2,000 characters of its mission, then `mission_more` | none; `fleet list` and `fleet status` come nearest, and `config mission read` for a mission |
| `fleets` | nothing | none | none; `fleet list` comes nearest, from the saved configuration |
| `channel` | `fleet`, `limit` | 120 messages; 1 to 500; no next page; the last 10 check-ins; replies followed 32 steps back, looking up 1,000 older messages at most; the last 50 answers, for one team only | `message list --since TIME`, `message show`; `checkin list` |
| `tasks` | `fleet`, `cursor` | 200 on a page, then `task_page.next_cursor`; each card's last 5 assignments; 50 issues beside the cards; with one team's first page its open `goals`, 20 of its newest 100, each with its newest 200 open tasks, then `more_goals` | `task list --state all`, 100 on a page |
| `waiting` | `fleet` | 100, oldest first, then `more`; no next page | `task permission list` for the requests and `inbox` for the questions, one team at a time |
| `keys` | `fleet` | 100 that don't work, oldest first, then `more`; 100 others, by service, then `more_others`; no next page | `connector keys list`, one team at a time |
| `connectors` | `fleet`, one team, required | one team; the list is made anew, in 12 of the 15 seconds | `connector keys list`, which also says where each value is kept |
| `jobs` | nothing | none | `host supervision failed`, which lists bots too |
| `finished` | `since`, required; `state`, `completed` unless it says `failed` or `cancelled`; `fleet`, `cursor` | 50, newest first, then `next_cursor` | `task list --state completed --since TIME`, one team at a time |
| `tasks/ID` (`wi_` and 32 hex digits) | `fleet`, one team, required, up to 240 characters | 100 assignments with 100 events each, 500 events, 100 issues, 50 questions (all that wait, then the newest), 8 report messages; past 2 MiB the oldest questions that no longer wait go first, then the oldest reports, then `report_threads` and `reports_window` are missing; an assignment's `brief` that no longer fits is null; a task over 2 MiB without them is `unavailable` | `task show ID`; `task question show` for a question |
| `identities` | `fleet` | 200, last seen first, no next page | none; `plane registry` comes nearest |
| `inventory` | `fleet` | none | `plane registry --type bot`, `project` or `library_item`; `--show TEAM` for `manager` |
| `equipment` | `alias`, required | one bot | `plane registry --show ALIAS`, `--history ALIAS` |
| `org` | `fleet`; without it, the first team by name | one team | none; `fleet show` comes nearest, from the saved configuration |
| `utilization` | `fleet` | 7 days | `fleet utilization` |
| `search` | `q`, `fleet`, `limit` | 50, newest first; 1 to 200; no next page; every word of `q` has to be in a message | none |
| `presence` | `fleet` | none | `fleet status`, `bot status BOT` |
| `trust` | nothing | 5 reasons | none; `plane doctor --json` comes nearest, with health checks |
| `stream` | `cursor`, `once` | 500 rows at a time, looked for each second; see below | none |
| `grid` | `fleet`, `focus` | 10 lines of each terminal, 2,000 of the one in `focus` | none |

Commands start with `claudlobby`. Most share the records and not the exact shape.

> **Don't build on `grid`.** It carries the raw text of bots' terminals, which can hold anything, and it is meant to go. Use `presence` to say whether a bot is up.

**`waiting` is the list for "what needs me".** `tasks` shows the newest 200 and says only that something waits, so an
old request can be missing from it. A row's `kind` is `question`, or what is asked for: `merge`, `deploy`, `spend` or
`delete`. `project` and `branch` are what the bot wrote; that the team has the project is checked when someone answers.
`target` is what the bot asked for; its conditions and its reason are only on the card, so a row is never enough to
approve by. A title longer than 300 characters and a question longer than 2,000 are cut and end in `…`. Who asked a
request is proven. For a question `asked_by_uid` and `asked_by_alias` are the name the bot gave; `asker_uid` and
`asker_alias` are who is proven to have asked, and the bot an answer goes to, or null.
A question's `question_id` names it for an answer (`event_id` is the same value). It leaves the list once a person
answers it, a bot takes it back or its task ends; a question asked before questions stayed also once the task moves on. `cannot_answer` is
null, or says why nobody can answer it: `not_proven` when nothing on the computer proves which bot asked, or when what
was recorded about it later can't be read; `start_team_first` when the team keeps no words and its bot is not running.
Only such a team has to be started first. For any other, the answer is kept and goes out later.
A request leaves the list once it is answered, or once its task ends or goes to another bot, since nobody can
approve it then. Say "nothing is waiting" only when `waiting` and `unread` are both empty and `more` is false: `unread`
names the teams that could not be read in full. When `more` is true, ask team by team with `fleet`: one team's long list
can hide another's. A team with more than 1,000 requests on record is in `unread` while one of
the older ones was never answered, even if its task has ended. A request from a bot that has left the team is still listed,
though it can't be approved. Showing a request does not mean that this road can answer it: an approval needs an answer
run, and a question the [`answer` action](#answering-a-question).

**`keys` and `jobs` are what a person has to put right on the computer.** Their `data` never has a value or a part of
one, a line of a log or a path. A problem's row goes away by itself once the thing works again. `keys` also lists the keys
without a problem, in `others`. It is the part of `connectors` that the hourly check recorded, for every team at once.
- A row of `problems` is one key in one `place`: `computer` for what every team there reads, `team`, or `bot`. `place_bot`
  names that bot, and is null when several bots each have one of their own. `teams` are those that have it from
  there, with the bots that need it. `since` is when it was found. `id` names the row: the key and where it is set, and the
  team unless it is one problem for all of them. It can change when `why` does.
- `why` says what is wrong by the newest answer: the provider refuses the key (`rejected`), the key can't do what the bots need
  (`lacks_permission`), there is none (`missing`), or another setting that goes with it is wrong (`other_value`).
  `fix_key` is the one to change: the key itself, but for `other_value`. Two of them are no key: `github-sign-in`, the computer's
  own sign-in to GitHub, and `alert-chat`, the chat that a team's alerts can't reach.
- `help` says what a person does. `set_key` has the `command`, which asks for the value in a terminal of the person's own, and
  `window`, the row that [the computer's own window](#the-window-that-takes-a-key) opens for. No screen of the website takes a
  key. `window` is null with every other code. An older computer leaves it out: show the command there. `sign_in_github` has a
  `command` too. `change_shared_file`, `change_team_file` and `change_bot_file` name
  the kind of file, with no command: [Replace a key](../runbooks/replace-a-key.md) has the steps. A Telegram token that nothing
  sets has `change_bot_file` with the place `team`. `alert_chat` has no command either.
- A row of `others` has the same `id`, `service`, `key`, `place`, `place_bot`, `teams` and `help`, which here says how a person
  replaces the key. `state` is what the last answer said: `fails` (and that isn't on record as a problem yet: `help` names what
  to change), `no_answer` (the provider gave none), `works`, or `not_tested` (nothing tests such a key). Where the bots or teams
  of one row got different answers, it is the first of these in this order. `checked_at` is when that answer came, or the
  newest of equal ones.
- A key that is a problem in one of the teams asked about is only in `problems`. Some values are tested only as a part of another
  key, such as a GitHub App's ID with its private key: they have no row. Of the two that are no key, `github-sign-in` has the
  command that signs in anew, and a working `alert-chat` has nothing to replace: a team's settings file names that chat.
- An older computer leaves `others` and `more_others` out: that is "can't tell", never "no keys".
- For a `place` of `computer`, say on the row that replacing the key replaces it for every team on that computer. Asked for one
  team, `teams` has that team alone.
- `keys` shows what the last check recorded. That runs hourly, so a key changed in a file stays listed until the next one, or until
  `claudlobby --fleet TEAM host credentials check`. A key set with the command is tested at once.
- `checks` has a row for each team. `hourly` says whether its check is switched on, or null when that can't be told.
  `checked_at` is when all its keys were last checked, or null when that isn't on record; a team without any key has none
  either. `unsure` is how many keys are not in `problems` and have no answer that they work. `others` says which they are. A
  bot's tool whose keys can't be told is counted too, and has no row.
- `unread` names each team with a record that isn't in the expected shape. Nothing of that record is shown.
- Say "every key works" only when `problems` and `unread` are empty, `more` is false, and each team has `hourly` true, `unsure` 0
  and a `checked_at` of the last few hours. Say nothing otherwise, or say what can't be told.
- Claude's sign-in isn't here: `presence` says `signed_out`.
- `jobs` has the installation's own jobs, with `fleet` null, and its teams'. Nothing of another installation on the same
  computer is in it. `job` is the name in the installation's settings, such as `disk-monitor`. A row's `state` is `failed`
  when the last run failed, or `restarting` for a service that ended with an error and is about to be started again. One that
  fell over once is `restarting` for a few seconds: show it when a second read, a minute later, still has it. On a Mac such a
  service isn't listed.
- An answer whose own `state` is `unavailable` means that the service manager gave none. That is "can't tell", never "all is well".

**`connectors` is one team's connectors and keys as they are now.** `keys` has what the hourly check recorded.
`connectors` looks: at the team's files, at its running bots and at the last test of each key. So a key that a person saved
by hand is there at once, and each bot says whether it runs with the saved value. The computer makes the list anew for
each read, in a process of its own that ends with its answer, and gives that 12 of the read's 15 seconds. It makes one list
at a time: two more reads wait up to 4 seconds for their turn, and a further one is told `unavailable` at once. Read it when the screen
opens and after a press, never in rounds. Its `data` never has a value or a part of one, a path, a line of a log or the words
of a check. A name that a team's own file or a record holds is there only when it is a plain name. It does show which services a team uses and which bots use them, also to a session over the
website's page, which reads it for the computer's own teams, as it reads `keys`.
- `services` has each connector that a bot of the team lists, and each that one of its keys belongs to. `id` is the
  catalog's own short name, or for a team's own connector the name of its file, which can be `dir/name`. `name` is what a
  person calls the service, or null for one that the catalog doesn't have: show the `id` then. `own_file` is true when a file
  of the team's own says what the service is, in the place of the catalog's or beside it. Mark such a service: the file can
  name any key, and it keeps the catalog's `name`. A key that two services need is under both. `bots` are those that list it or use one of its keys. Two services can have one `name`: `github` and
  `github-app`, whose keys are the three values of the team's GitHub App.
- A key is one value from one place. `place` says where the value comes from: `computer` and `installation` are files that
  other teams read too, `team` is the team's own, `bot` is a file of `place_bot` alone (its Telegram channel's too),
  `team_file` is what the team's settings file gives `place_bot` itself, and `claude_settings` is a Claude settings file.
  It is null when nothing gives a value that can be read. `set` is true, false, or null when that can't be told.
- `state` is what the last test of the value in that place said: `works`, `fails`, `no_answer` (the provider gave none),
  `not_tested` (nothing tests such a key) or `never_tested` (not since it is in that place). It is null for a key that is
  not set, and when the last tests can't be read. `checked_at` is when that test was, or null.
- While a problem is open for the key and for one of these `bots`, `since`, `why` and `fix_key` are what `keys` says of it.
  They are null otherwise.
  `help` is there either way, in the shape it has in `keys`: what sets or replaces the key, with the row that
  [the computer's own window](#the-window-that-takes-a-key) opens for. It is null for `claude_settings`, which no step of
  this road changes.
- `id` is the one that `keys` gives the same key, so a problem's row there and a key here are the same one. Two keys here
  can have one `id`: the Telegram tokens of several bots are one row in `keys`, and only the token that fails has the
  problem here. `place_bot` tells them apart, and for two bots' own Claude settings files `bots` does.
- `bots` on a key are those that use it from that place. `runs_with` says what the bot's running session has: `current`
  (the saved value), `another`, `none`, `not_running`, or `not_known` (the bot was not seen, or reads the value in a way
  that a look doesn't show). `restart` is true when a restart would give the bot the saved value, and false for one that is
  stopping. Say so in words: this read starts nothing. `instead` names the key that the bot has in the place of this one, where one of two is enough, so a
  key that is not set is no fault for that bot.
- `other_keys` has the team's keys that belong to no connector, in the same shape. `used_for` says what each is for: a
  `kind` of `telegram` (a bot's token, and `name` is the bot), `tool` (a tool of that name reads it) or `project` (a
  project's own secret), with its `name`, or null for a tool that the settings call by something else than a plain name.
- `github` says how the team's own GitHub App stands, by what is saved on the computer and by each bot's settings.
  Nothing asks GitHub, so it doesn't say which repositories the App reaches. `state` is `not_linked`; `waits` (an App was
  made and its number and key are saved, and where it is installed is not yet); `linked_unused` (all three are saved, and
  no bot signs in as the App); or `in_use` (all three are saved, and `bots` sign in as it). It is null when only a part is
  saved, when a file that may set one of the three can't be read, or when no bot is known to use the App and one may:
  `cannot_tell` says which, and names that bot. It names such a bot beside `in_use` too. `bots` are those that sign in as this App, or will
  once it is installed. One with an App's values of its own isn't among them, nor is one that uses an App saved for the whole
  installation, which reads `not_linked` here.
- `sign_ins` has what the bots sign in with that is no key of a service. Claude's is an account (`place` is `account`, and
  `key` and `set` are null: `presence` says `signed_out`) or a key by name, with the place of its line. `refused` names
  each bot that Claude refused, since when, and whether that was this sign-in (`current`), `another`, or `not_known`.
  GitHub's is the computer's own sign-in, listed when a bot uses it. It has a `state`, the `id` and `help` of its row in
  `keys`, and `since` and `why` while its problem is open.
- `could_add` has each service of the catalog that the team doesn't have: `id`, `name`, `own_file` as in `services`, and `keys`, the names under which
  its keys would be saved, both of a pair of which one is enough. `keys` is null for a service whose file can't be used. Nothing on
  this road adds a service yet.
- `cannot_tell` names what could not be read, so that nothing that is missing reads as "none". `what` and `why` are
  codes. `tool` with `unreadable`: which keys the tool `tool` of `bot` reads is not known. They are not listed, and until
  the tool can be read nobody can set or remove a key of the team. `tool` is null for one that no library has. `connector` with `unreadable`: the file of `service`
  can't be used, so the keys it needs are not all listed. With `not_read`: `service` is a guide in a folder that `bot`
  lists, and the keys that it names are not listed for that bot yet. With `not_found`: `bot` lists a connector that no file exists for.
  With `not_a_name`: `bot` lists one by something else than a plain name of at most 40 characters. Neither of the last two is
  listed, and what stands in the settings isn't repeated. `key` with `not_a_name`: something that `bot` uses names a key that
  `connector keys set` can't save one under, as with small letters, or that looks like a key itself. `keys` can have it. `last_tests` with
  `unreadable`: no key has the answer of its last test, and no problem is shown. `last_tests` or `problems` with
  `not_in_shape`, and `problems` with `unreadable`: an answer or an open problem may not be shown. `github` with
  `partly_saved` or `unreadable`: see `github`. `bot`, `tool` and `service` are null where the code has none.
- An answer whose own `state` is `unavailable` means that the list could not be made. That is "can't tell", never "no
  connectors": keep the last answer on screen with its time. An empty `services` under `ok` is a team without connectors.
  `unknown` means that no team was named, or one that this computer doesn't have.
- Of the two rows in `keys` that are no key, `github-sign-in` is in `sign_ins` here, and `alert-chat` is only in `keys`.

**Questions and answers read back.** A question waits until it is answered, the bots take it back or its task ends;
progress on the task does not end it. So one task can have up to 10 waiting: `waiting` has a row for each, and a card's
`attention_question` is the one that has waited longest. `tasks/ID` has the task's `questions`, oldest first, each with its `state` and, once
answered, its `answer`. `channel` has `answers` for one team, newest first, each with the bot's `question`, so a room needs no
second read; asked for the whole computer, it leaves the field out. An `answer` says who gave it, when, on which road
(`via`) and how far it got: `bot`, `notified`, `waits_for` and `later`, as under [Answering a question](#answering-a-question).
- `text` is null with `withheld: true` when the team keeps no words.
- `questions_window` and `answers_window` go with them. `truncated` means that some are left out. `unread` means that one of
  them can't be read, so an empty list does not prove that there is none.
- The message that carries an answer to its bot is in `threads` as well. `answers_question` on a message in `channel` is
  then the `question_id`, for one team and for the whole computer. When that answer is in `answers`, show the message as
  part of it, never as something the person wrote besides, and take how far it got from the answer and not from the
  message: a first try that failed may still go out by itself.
- When it is not in `answers`, because it is older, can't be read or you asked for the whole computer, never drop the
  message: show it, marked as an answer. `channel` with the message's `recipient_fleet` as `fleet` has the newest answers.
- `answers_question` is null on every other message, and when the records don't prove it or can't be read. Then show the
  message as it is. A computer that was not updated leaves the field out.
- After a restored backup an answered question can wait again. Never say that nobody has answered it.

**`finished` is the list for "done today".** The browser sends the moment the day began where the person is, as
`since`, with its zone: `2027-01-15T00:00:00+01:00`, the plus sign written as `%2B`, or the same moment in UTC with a `Z`.
The computer never works out "today" and answers `invalid` to a time without a zone. What counts is when a task ended,
not when that was recorded. A task ends once, so it is in the list once.
- `summary` is what the bot wrote when it ended the task: its result, or its reason for a failed or cancelled one. Past
  280 characters it is cut and ends in `…`; `tasks/ID` has the rest. `summary_state` is `captured`; `withheld` when the
  team keeps its words private; or `missing` when none are on record and nothing says why. With the last two, `summary` is null.
- `finished_by_alias` recorded the end, and is null when nothing says who did. That is often the lead and not always, so don't call it the lead's summary.
- `links` are what the report named: `pr_url` with `pr_role` (`authored` or `reviewed`), `artifacts` and `issues`. Null
  in the last two means that no report can be shown, never that there were no links. A bot wrote them and any kind of address is
  possible: make a link only of one that starts with `https://`.
- `review` has `by_alias`, `verdict` (`approve`, `changes` or `unclear`), `at` and the `commit` judged last. Only a review
  by a bot that checks the team's work, on this task, is found: one with the role `reviewer`, or one called `reviewer`
  that has no role of its own. So null never means that nobody checked: another bot may
  have, or the team keeps its words private. With null, say nothing. Nothing records which commit the task ended with, so
  say "checked by", never that the finished work is what was checked.
- **Finished is what the bot says,** not that it is right or that it is live.
- Files, changed lines and tests aren't in it, because nothing records them.

Say "nothing finished" only when `finished` and `unread` are both empty: `unread` names the teams that could not be read in
full on this page, so add it up over the pages. A `next_cursor` goes with the same `since`, `state` and `fleet`. What ends, or is
recorded late, while somebody turns pages may be missing from them: ask again from the start.

**`stream` stays open.** It has 15 seconds to open and takes none of the 8 places. It starts after the
`Last-Event-ID` header when that is digits, else after `cursor`, else from now. First comes `retry: 3000`, then an
`id` with `data` for new records, or `: ping` when it has none to send. An `event: source` says that the records
can't be read, once for each kind of failure, and again if it comes back after a good look. The next `data` means they can be; a ping can mean either. With `once`
other than 0 it closes after one round. Over SSH it is closed after 5 minutes or 8 MiB. Whatever ended it,
open it again with the last `id`.

**A message in `channel` can carry `recheck`,** and no example has one. It is on the computer's own requests to
the lead for news of late tasks. Its `state` is `sent`, `not_sent` or `unknown` (no proof either way, never
"failed"). Show such a message as an event, not as somebody's words.

### How a read says no

Look at the HTTP status, then at `state`. A `state` other than `ok` can come with status 200.

| Status | `state` | Means |
| --- | --- | --- |
| none | | The computer didn't answer. |
| 200 | `ok` | `data` is the answer, and may be empty. |
| 200 | `idle` | Nothing is recorded for that bot or team. It does not mean a resting bot. |
| 200 | `unknown`, `not_found`, `invalid` | No such team (or none named, for `tasks/ID` and `connectors`), no such task, or a page cursor that lapsed or isn't one. |
| 200 | `unreadable` | The records took too long. Asking again may work. `presence` still sends `data` then, with `recorded_unavailable: true`. |
| 200 or 503 | `unavailable` | The answer can't be given now. |
| 400 | `invalid_request` | A read or a query key that doesn't exist, or a task id that isn't one. |
| 422 | no `state`, only `detail` | A `limit`, or `stream`'s `cursor` or `once`, that is empty or not a whole number, or `equipment` without `alias`. The `cursor` of `tasks` is any text; a wrong one is the 200 `invalid` above. |
| 403 | `denied` | No session, or another website. Connect again. |
| 405 | `denied` | Not a GET or a HEAD. The OPTIONS a browser sends first is answered, here and for the POSTs below. |

`remediation` is written for an operator. Write your own words.

## Actions

`POST /api/owner/connected/actions/STEP`, JSON up to 32 KiB, with exactly the fields in the examples. Every POST,
to setup too, needs the session's token and the headers `Content-Type: application/json` and
`X-Claudlobby-Owner: 1`. The website's road takes an answer up to 2 MiB from `context` and 32 KiB from the others.

| Kind | Steps | Who gets it | Works from the website today |
| --- | --- | --- | --- |
| `message` | `context`, `send`, `receipt` | any bot `context` lists, 100 at most | yes |
| `nudge` | `context`, `prepare`, `send`, `receipt` | the lead, about an open task, still with the same bot or with nobody | **no** |
| `feedback` | the same four | the lead, about any task still with the same bot, finished ones too | **no** |
| `answer` | `context`, `send`, `receipt` | the bot that asked the question | **no**, until the website's connection carries it |

1. `context` takes the team as `room`, and for every kind but a message its `kind` too. It says who can get one and gives `scope`. Send `scope` back exactly as it came. For a message or an answer it also says who is asking: `viewer_alias` is the name their own messages carry as `sender_alias` in `channel`.
2. For a nudge or feedback, `target` also names the task and its `assignment_id` (null when nobody has it), and repeats the release fields as `context` gave them: a `release_id` alone, or a null one with `source_revision` and `config_fingerprint`. `prepare` gives `semantic_sha256`, which the next two steps carry.
3. `send` takes 1 to 2,000 characters (an answer up to 4,000 bytes), not only blanks, and a `request_id` you make, a lower-case UUID. Make one for each press and keep it. Give `submitted_at` with its time zone. Allow 45 seconds; every other step has 15.
4. `receipt` takes the same fields without the words, and can be asked again and again.

The next table and the paragraph on a refused `send` are for messages, nudges and feedback. An answer has [its own](#answering-a-question).

| `status` | Say | Then |
| --- | --- | --- |
| `delivered` | delivered | done |
| `recorded` | saved, not confirmed | ask for the receipt again later; if it stays so, the person decides whether to write again |
| `unknown` | not sure it arrived | ask for the receipt; the person decides whether to write again |

**`recorded` is not "sent".** The computer saves a message first and sends it then, so a message that never left
is `recorded` too: see `recorded-and-the-send-failed` in `actions/message`.

**A refused `send`:** with `"effect":"not_started"` this press sent nothing, which says nothing about an earlier one
with the same `request_id`. Without it, a 403 or 503 on `send`
means "unknown": ask for the receipt with the same `request_id`. A second `send` under a new id could
say it twice. The same id with other words sends nothing and answers `unknown`.

**The other refusals:** 403 `denied` for anything from a missing session to a misspelled field, 404 for a step
that doesn't exist, 405 for anything but a POST, 409 as told below, and 503 `unavailable` when the computer can't
say, or already does 8 of these.

**Permission:** the start of a new team allows messages. `context` goes through three answers on the way: 503
`unavailable` while the bots are being made, 403 `denied` until messages are allowed, then 200. The 200 can come
while `team.start.state` in `setup/state` still reads `launching`: the computer allows messages as soon as the team's
lead is up, while the other bots still start. So `context` decides whether a person can write, and
`team.start.state` only words a refusal: `launching` means wait, and `goal_unsent` or `unfinished` means one more
team run, with no goal. With `running`, a 403 is a real no. The 409 `messages_pending` comes only from `context`,
while an older guided setup's launch is finishing.

- **While it reads `launching`, offer only the lead, or a bot that `presence` shows up.** Neither the 200 nor
  `running` says that a bot is up: `presence` does, bot by bot. A message to a bot that has not started yet is
  saved and not sent. It answers `recorded` and stays so (`recorded-and-the-send-failed` in `actions/message`),
  nothing holds it back for later, and the same `request_id` sends nothing again: writing once more takes a new
  press, with a new id, when the bot is up.
- **In the first seconds a message to the lead can answer `recorded` too,** because the lead is still in its own
  first turn and takes the message after it. Say "saved, not confirmed", as for any `recorded`. A second press
  under a new id can then arrive as well.
- **`failed` can come with messages allowed or not.** With a 200, a bot did not come up, or the start was cut off,
  after the lead was let in: show the failure and its `bots`, and leave the message box open. With a 403, the
  lead never came up, or the start failed before it was let in. `context` says which of the two it is.

Nudges and feedback are allowed only in the computer's terminal, with `claudlobby host owner allow-actions`. Answers are allowed
there, too: `claudlobby host owner connect` asks for them together with messages, and later for teams that have only messages.
The start of a team a person put together allows them with messages when [the page asks for it](#a-team-a-person-put-together).
`claudlobby request show REQUEST_ID` is the receipt there;
`message send`, `task nudge` and `task feedback` send, and `task question answer` answers.

### Answering a question

`target` is the question as `waiting` or `tasks/ID` gives it: `recipient` is its `asker_uid`, and `task_id` and `question_id` are
its own. The words are in `body`: at most `max_bytes` from `context`, counted in UTF-8. A new line and a tab are fine; other
control characters, and those that turn the direction of the text, are refused. An answer is recorded once and sent to the
bot once. It approves nothing.

| `status` | With it | Recorded? | Means |
| --- | --- | --- | --- |
| `answered` | `bot`, `notified`, `waits_for`, `later` | yes | This press is the answer. |
| `already_answered` | `answer`, with `text`, `withheld`, `by`, `at`, `via` | the first one stays | Somebody was faster. Show their words. |
| `closed` | `why`: `withdrawn`, `passed` or `task_ended` | no | The bot took the question back, the task moved on (older questions only), or it ended. |
| `not_found` | | no | No such question in this team. |
| `not_proven` | | no | Nothing proves which bot asked. Offer a message instead. |
| `start_team_first` | | no | The team keeps no words and its bot is not running. |
| `busy` | | not yet | The task was being changed, or the same press is still on its way. Press again. |
| `unknown` | | can't tell | Press again. If it stays so while the question still reads `waiting`, press under a new id. |

**Pressing again is safe, unlike for a message.** The same `request_id` with the same words gives the first result and never
reaches the bot twice. So send the same press again after `busy`, `start_team_first`, `unknown`, a lost reply or a 503. Under
a new id the first answer still wins, and the second press gets `already_answered`. The same id with other words changes
nothing and answers `unknown`. A `receipt` answers `answered`, with how it stands now, or `unknown` when no answer is
recorded under that id.

**`answered` means recorded, and `notified` whether the bot has it.**

| `notified` | Means |
| --- | --- |
| `true` | The bot has it. |
| `false` | Not yet. With `later: true` it goes out by itself, and `waits_for` says what is in the way. With `later: false` nothing sends it: the team keeps no words, or the computer could not note that it waits. Offer to send it as a message. |
| `"held"` | An update is restarting the bot, which gets it afterwards. |
| `"unknown"` | It was sent, and nobody can say whether it arrived. |
| `"task_ended"` | The task ended first, so it is not sent. |
| `"cannot_send"` | It can't be sent any more, for example because the bot has left the team. The person can write to the team instead. |
| `"access_removed"` | The permission it was given under, or the link to the website, was taken back before it went out. A new permission does not send it. |

`waits_for` is `bot` (not running, or not ready), `sign_in` (signed out of Claude: after a sign-in it needs a message, and the
answer follows its reply), `menu` (a menu or a question is on its screen), `input_box` (it shows no input box) or `typed_text`
(text waits in its input box). It is null for every other `notified`. With `false` and `later: true`, null
means that nothing seen is in the way: say that it is on its way. The next try comes within about a minute. Treat one you don't
know like `bot`.

**"Saved" comes before "arrived".** The answer is recorded before the sending starts, but `send` returns only after the wait for
the bot. So a page may ask for the `receipt` while its own `send` still runs: it says `answered` as soon as the answer is
recorded, and `unknown` before that. Say "Saved" then, and the rest when the `send` returns.

| What | When it comes |
| --- | --- |
| recorded, by the receipt | before the sending starts; 0.1 s after the press where it was measured |
| `false` | about 0.5 s after the press, when the bot is stopped or its input box is not free |
| `"task_ended"`, `"cannot_send"`, `"access_removed"` | without a wait, since nothing is sent |
| `true` | as soon as the bot confirms it, about 2 s after the press for a bot that was idle, within a wait of 10 s |
| `"unknown"` | after about 11 s: the wait, and a look whether the bot's Enter got lost |
| a 503 | after 45 s, for example while the bot is starting or compacting; the receipt then says what is recorded |

The times were measured on a Mac with a stand-in for the bot; a small computer is slower.
- While the `send` runs, give no reason why the answer waits. A receipt can name one too early.
- Nothing else may run beside the `send`.
- Over SSH the receipt needs a second connection, and that is untested. A page that can't get one waits for the `send` and
  says that it is still sending, never that it failed.

**An answer that was refused** with `"effect":"not_started"`: this press recorded nothing, which says nothing about an earlier one
with the same `request_id`. After a lost reply, look at the task's `questions` before you say that nothing was saved. The `code` is there when the person can do
something about it: `answer_empty`, `answer_too_long`, `answer_not_allowed_characters` or `answers_not_allowed`.

**Its permission is its own.** One for messages does not cover answers; the yes to a new team's card gives both when that
card says so. Without it `context` refuses with 403 `denied` and the
`code` `answers_not_allowed`: say that answering needs a yes at the computer, where `claudlobby host owner connect` asks for it.
Taking messages back for a team takes answers back with them; answers can also be taken back alone. A 403 without a `code` is as for a message.

## The window that takes a key

A person types a key in a window that their own computer serves, so no page of the website can read it. The website opens
the window and learns nothing from it. The examples are in `actions/key-window`.

1. **The app asks for a pass at the press:** `POST /api/owner/connected/key-window`, with the headers of an action and the row
   from `keys` or `connectors`, a key's `help.window`, sent back as it came. To paste several keys at once, send the team with `bot` and
   `key` null, or one bot's name and `key` null.
2. **`/workspace` opens the tab and sends the pass.** The app can't: its frame may neither open a tab nor send a form. It hands
   over the pass and which saved computer it is for, and never an address. `/workspace` looks up that computer's address. It
   opens a new tab at the person's press and, once the pass is there, sends a form into it: `POST https://COMPUTER/key/open`
   with the one field `pass`. The form goes under `strict-origin`, since the computer wants the website's address as the
   `Origin`. When no pass comes, `/workspace` closes the tab.
3. **A pass opens one window, once, within `expires_in` seconds.** A newer one for the same row ends the one before. A pass
   that opens nothing gets a page that says so and sends the person back to the app. Loading the window again counts as a
   second use.
4. **Read `keys` again when the person comes back to the app.** The window tells the website nothing, also not that it was
   closed.

It works only on a device in the person's own Tailscale: a session over the website's page gets no pass, and the computer's
address can't be reached from there either. Say so before the press. No permission is asked for beside the session. The
person says yes once for each save, in the window, which also names the bots that restart.

| Answer | Means |
| --- | --- |
| 200 | `pass`, for `/workspace` alone. Keep it nowhere. |
| 400 `invalid_request` | The row is not one of the three fields in their form. |
| 403 `denied` | The session has ended, or the device isn't on Tailscale. An older computer answers this too, so go by `help.window`. |
| 503 `unavailable` | The computer can't say right now. Press again. |

A pass is given for any row of that form. Whether the window can take the key it says itself: it takes no key that is a
file, none that every team on the computer reads, and none that no bot needs. There it names the command.

At the computer's own screen a person can open the same window with `claudlobby connector keys set --window`. The website has
no part in that.

### The same window for a GitHub App

A person gives a team its own name on GitHub in that window too. Ask for the pass with `{"fleet": TEAM, "link": "github"}`, and
do the rest as for a key. The window then

1. asks whose repositories the team's bots are to work in, and says what the App may do there,
2. sends the person to GitHub in the same tab, with GitHub's form for a new App filled in. They confirm it there,
3. comes back from GitHub at `https://COMPUTER/key/return`, once, within an hour. The computer fetches the App's key from GitHub
   and saves it,
4. sends the person to GitHub in a tab of its own, to choose the App's repositories, and sees by itself when that is done. It
   restarts the bots whose settings give them the team's App, and says what is left to do in `fleet.yaml`.

For a team that has an App the window shows how that one stands, so a person can come back to it. It makes no second one,
unless the first is on no account yet. The website learns nothing from it here either: read `keys` again.

At the computer's own screen `claudlobby --fleet TEAM connector link github` opens the same window.

## Setup operations

`POST /api/owner/connected/setup/OPERATION`, JSON up to 32 KiB, with exactly the fields listed. 15 seconds
unless the table says otherwise. The website's connection takes answers up to 128 KiB, and 512 KiB for
`instructions`. `generation`, `attempt_id` and `request_id` are lower-case UUIDs, `config_fingerprint` is 64 hex
digits, `source_revision` 40 or 64, and `bot` is a small letter and then up to 39 small letters, digits or `-`.

| Operation | Takes | Limits | The same on the command line |
| --- | --- | --- | --- |
| `state` | `{}` | `requests_waiting` stops at 99, and is null when it can't be counted | none; `host status` comes nearest, for the computer alone |
| `requests` | `{}` | 20, newest first, then `more`; `unread` names the teams not read in full, and is null when the computer can't tell for any team | `task permission list`, one team at a time |
| `projects` | `{}` | 20 a team, then the team's own `more`; 50 repositories; 2 seconds of looking in all, 1 for each look, after which a copy reads `unknown`; the last `more` is about the repositories only; `unread` names the teams that couldn't be read | none; `project list` comes nearest, without copies or repositories |
| `team` | `{}` | only before a team is started, and before an older guided setup has a plan | none |
| `instructions` | `bot` | as `team`; 256 KiB for the whole answer, else `too_long: true` | none |
| `signin-begin`, `signin-status`, `signin-cancel` | `generation`, `attempt_id` | the first try within 15 minutes of the link run's yes, later ones while 50 seconds of its 25 minutes are left; 10 tries, one at a time, 10 minutes each | none |
| `signin-code` | those and `code` | 2,305 characters; before `expires_at` | none |
| `context` | `{}` | | none; `host owner setup-status` comes nearest |
| `preview` | `generation`, `goal` | goal 2,000 characters; 90 seconds; good for 10 minutes | none; `fleet setup --plan-only` comes nearest |
| `launch` | `generation`, `request_id`, `config_fingerprint`, `source_revision` | 45 seconds | none; `host update status` shows the update it became |
| `receipt` | the same four | | none; `host update status` comes nearest, without checking whose launch it was |

The first five need only a session. The sign-in operations need the approval a link run makes, or an older
team approval that still stands; under that one, all tries on the computer count towards the 10. The last
four belong to the older guided setup, and new screens start a team with a team run instead.

**Signing in:** make an `attempt_id` for each try. `signin-begin` with the same one only looks at that try. While
`retryable` is true, a new one starts another. When `state` is `waiting`, `url` is the page to open and
`expires_at` is the last moment a code is taken; the time the computer needs is already off it (20 seconds, and 60 more when a new sign-in replaces a saved one, to try it first). The code is
everything Claude shows: a part, `#`, and then the `state` that is in `url`.

**Signing in again:** offer it only while `state` has `provider.can_replace: true`; it is left out while a
replacement would be refused for what is saved, for a sign-in under way or for an update, and on a computer too old to know it. The computer's guide takes `link_claude: "replace"` for a new sign-in in place of the saved one;
`true` is refused then: `already_linked`, or `credential_present` when the saved line is empty. The card says `replaces: true` only when something is replaced. The saved one
stays until Claude has answered once with the new one, so after every other ending it is still there, except perhaps after `interrupted`: read `state`. Once the approval's
code was sent, another try needs another yes. In a second tab `signin-begin` is a 403 while the first tab's try goes on:
read `state`, and follow the try it names. `setup/replacement` has all of it. A bot keeps the sign-in it started with; the
computer restarts by itself, when it is idle, each bot Claude refused.

**How they say no:** 403 `denied` for everything from a missing session to a misspelled field, 404 for an
operation that doesn't exist, 405 for anything but a POST, 503 `unavailable` when the computer can't say. No
reason is given, so check lengths and names before sending. Two 503s are ordinary: `context` where nothing was
ever approved, and `projects` on a computer that was never started. An approval that was taken back or ran
out is a 403, and a started computer with no team answers `projects` with empty lists.

**`state` says when it can't tell.** `teams` or `requests_waiting` is null then, and `team.start.state` or
`team.projects_change.state` is `unknown`. A 0, a `none` and a null `projects_change` mean that it looked and there
is nothing.

**After a start that was cut off,** `team.start` says what to offer. `none` with a `line`: Start, which clears the
old one. `failed` with `kept_file`: "Start again", a team run with `again: true`; the person's changed file stays, and
the card names it. `failed` without it: only setup's `update-continue`, with the start's `request_id`, goes on with
it (14 under [Handlers that look wrong](#handlers-that-look-wrong)). `failed` always has `bots`, the ones that the
start recorded as not up, each with a `why`: name them on the card. Once that is put right, `update-continue` tries
them again, and the list stays as it is until then. An empty list doesn't mean that all bots are up, or that none
is: the start stopped before it could tell, or something other than a bot is down. `line` says what is known.

**After a yes, watch `state`.** `team.start.state` goes from `launching` to `running`: the computer allows messages
and sends the goal, if there is one, by itself. It allows messages as soon as the team's lead is up, which can be
while the state still reads `launching` and the other bots start, and sends the goal once every bot is up. So ask
`context` from the yes on, and open the message box on its 200 (Permission, under [Actions](#actions), says whom to
offer then). `running` only says that this is over. `team.start.goal.state` says
what became of the goal, `team.start.live` whether any bot is up, `team.start.down` which bots were found down, and
the message `context` whether a person can write. `goal_unsent`, or `unfinished` when there was no goal, means that
the bots were started and nobody is finishing the start. Offer one more team run then, **with no `goal`**: its card sends the goal the computer kept, and
a goal in that run is refused as `team_exists`. That works after later updates too. `goal_unsendable` means that
the goal still waits: offer the run again when no update is running. When it keeps coming back, the last update ended
unhealthy, the computer's owner or its link changed since the start, or the team moved to another team file; after
those three the goal can only be written as a message. After a start with no goal is finished late, invite the person to write first: the
lead may no longer open the conversation. Only `failed` is an ending (what to offer then: above); no run on its own goes on from
it: `host update continue` on the computer can. `planning` and `planned` come before the yes.
`team.projects_change.state` goes from `changing` to `done`, `failed` or `refused`; `overview` says more of it
([Changing a team's projects](#changing-a-teams-projects)). An approval in `requests` holds
no reason, scope or review: those are only on the card of an answer run.
Neither `requests` nor `requests_waiting` holds an approval whose task has ended or gone to another bot: nobody can
approve it then. `answerable: false` is left for one that can't be answered from here, such as a merge into a project the
team doesn't have.

## Runs

What the session may not do, the person starts with a press, and the website's page runs it over its own
connection. All but `run_team`, `settings`, `add_bot`, `set_lead` and `take_off` are in the website's `lib/workspace-runs.ts`. It runs them on Linux computers only.

| Run | Carries | Does | A tab may press |
| --- | --- | --- | --- |
| `link` | nothing; the website's page sends neither `replace` nor `signin` yet | Asks to install Claude if it is missing, then to link it. `setup/signin-*` does the rest, or with `signin` the run itself. | every 30 seconds, 3 in 10 minutes, shared with `update` and `team` |
| `team` | `goal` (1 to 2,000 characters), or nothing; either with `again` (`true`) | Starts the first team. With nothing, it also finishes a start the computer did not finish. The website checks the goal's length, and that it is well-formed text with no NUL; the computer refuses more than one paragraph as `goal_format`. | the same three |
| `team`, with a team a person put together | `choices` (the team) and `team_id` (the website's own id for it, a lowercase UUID), and `again` (`true`) if you like. No page sends them yet. | Starts that team as the first one. See [A team a person put together](#a-team-a-person-put-together). | |
| `update` | nothing | Updates the computer, or goes on with an update that stopped. | the same three |
| `check` | nothing | Reads how an update stands. Only the page starts it. | every 20 seconds, 10 in 10 minutes |
| `answer` | `permission_id` (`perm_` and 32 hex digits), `decision` (`approve` or `decline`) | Records a yes or a "not yet" to one approval. | every 10 seconds, 10 in 10 minutes |
| `project` | `intent` (`add_project`, `new_project` or `remove_project`), `fleet` (up to 64 letters, digits, `-` and `_`, a letter or digit first), `name` (up to 40: lower-case letters, digits and `-`, a letter first) | Adds a repository the computer already has, starts a new one under a free name, or takes a project off. Every running bot on the computer restarts. See [Changing a team's projects](#changing-a-teams-projects). | every 30 seconds, 5 in 10 minutes |
| `run_team`, which no page sends yet | `fleet` (as for `project`), `do` (`stop`, `stop_now`, `keep` or `start`) | Stops one whole team, takes its stop back, or starts it again. See [Stopping a team and starting it again](#stopping-a-team-and-starting-it-again). | |
| `settings`, which no page sends yet | `fleet` (as for `project`), `target` (`team`, or `bot:` and a bot's name), `set` (one or more of `mission`, `name`, `voice` and `model`) | Changes what a team or one of its bots is called, its mission, and how a bot talks and thinks. The bots that it reaches restart. See [Changing a team or a bot](#changing-a-team-or-a-bot). | |
| `add_bot`, which no page sends yet | `fleet` (as for `project`), `bot` (one bot, chosen as for a team a person put together), `project` (optional: the name of the team's first project) | Adds one bot to a team that runs already. Every bot on the computer restarts, and the new one starts with them. See [One more bot for a team](#one-more-bot-for-a-team). | |
| `set_lead`, which no page sends yet | `fleet` (as for `project`), `lead` (a bot of the team, by its short name) | Lets another bot run a team that runs already. The two bots change places, and every bot on the computer restarts. See [Who runs a team](#who-runs-a-team). | |
| `take_off`, which no page sends yet | `fleet` (as for `project`), `bot` (a bot of the team, by its short name) | Takes one bot off a team that is stopped. The team stays stopped. See [A bot leaves a team](#a-bot-leaves-a-team). | |

- **Asking and hearing back.** A run is asked for with the fields above and ends in one of the endings below. `what-the-page-is-asked-and-says`, in the file of each run a person can press, has them all with every reason, as the two messages the website's page trades today with the view inside it. `the-page-stops-the-run` in `runs/check` has what can stop a run before its question.
- **Endings:** `approved`, `declined`, `timed_out`, `refused` (the only one with a `reason`) and `stopped`. `approved` means the person said yes and the computer took it, not that the work is done. For an `answer` it means the answer is recorded, and a "not yet" ends as `approved` too: go by the `decision` in the computer's result, which is `decline` after a no on the open card though a yes was asked for. Asking for an `update` starts nothing: `stopped` means the page brought its own Update offer into view.
- **Cards** come from the computer and say what the yes is for. Show all of it, and take the yes from a real click. A card lapses after 5 minutes, or sooner when what it asks about does. A plan's own `expires_at`, inside the card, is 10 minutes away; `change_settings`, `add_bot`, `set_lead`, `take_off` and a project's card stay open until then, because there is more to read. Where a person gave names, the cards of `answer`, `project`, `run_team`, `settings`, `add_bot`, `set_lead` and `take_off` also have `names`: what they called the `teams`, by alias, and the `bots`, by `fleet/bot`, that the card names. The short names stay in every other key. A name that another team there, or another bot of the team, goes by too is left out, and the key is missing where there is none.
- **On the wire,** the website's page starts the computer's guide with one of `link_claude` (`true` or `"replace"`; `"signin"` and `"signin_replace"` for [a sign-in over the run](#claudes-sign-in-over-the-run)), `start_team` (`{"goal": …}`, `{"choices": …, "team_id": …}` or `{}`, each also with `"again": true`), `answer`, `project`, `run_team`, `settings`, `add_bot`, `set_lead` or `take_off`. Each card arrives as a `proposal`, and the `decide` that answers it must repeat its `proposal_id` and `digest`. A refusal arrives as an `error` with a `code`. `every-frame-of-a-yes` and `every-frame-of-a-no` in `runs/answer` are two exchanges from start to end, and `a-picture-beside-the-card` is one with a picture of the change's page, which only a page that asks for it gets (`"pictures": true` in `answer`); the other examples show only what the cards say and what the run came to.
- **A no to an `answer`'s open card** counts when its `decide` has `approve: false` and the card's `alias` as its `actor_alias`: the "not yet" is recorded there and then, and the run ends as `answered` with the `decision` `decline` (`every-frame-of-a-no` in `runs/answer`). With `actor_alias: null` the card is only closed: `declined`, and the request still waits. A computer that wasn't updated says `declined` to both. So a page that sent a no with the name and hears anything but `answered`, or whose line broke, asks for a run with the `decision` `decline`: that run looks at everything anew, and the "not yet" is recorded once, however often it is asked for.
- **Time:** a press is good for 30 seconds. The page then gives 60 seconds to connect, 6 minutes to each step and to the first card, 11 minutes to Claude's install and 22 to an update.
- **Not on Linux,** the page stops with `failed` before any of the six. The computer's own guide says `not_here`.
- **Tried again by itself:** only a press the page sent straight to the guide, once, when the computer refuses before its card because the page has to look at it first.
- **Setup can ask with `detail_version`** and learn more: `an-install-was-cut-off`, `an-install-of-another-version-was-cut-off`, `a-start-never-handed-over` and `setups-folder-holds-something-else` in `runs/check`. Every value and what comes next: [Asking for the details](owner-ssh-carrier.md#asking-for-the-details).
- **Setting a computer up again.** After `incomplete` with the relation `other`, after `blocked`, and after a first start that didn't finish, setup asks `start-again-status`: straight away for a start of another version than the page's, where it never sends `update-continue`, and only after a failed `update-continue` for one of its own. It offers it only on `eligible`: the cases of `runs/start-again`. A removal that was cut off is `a-removal-was-cut-off` in both files: `blocked` in `runs/check`, `eligible` in `runs/start-again`, and one more press finishes it. A first start that didn't finish well is `eligible` for a page with another version, like `a-start-was-never-handed-over`; on Linux also when parts of it run, which are stopped and removed. `a-start-that-finished` is not, and has [a sentence of its own](owner-ssh-carrier.md#starting-again-on-a-computer-that-never-started). Every code: [what start again answers](owner-ssh-carrier.md#starting-again-on-a-computer-that-never-started).
- **Before an update** the website looks first, and starts it only when nothing else has to come first: `an-update-can-start` and `setup-has-to-come-first` in `runs/check` show both, with every field it goes by. It follows an update that already runs only when that goes to its own version.
- **An update can close itself:** it was refused while it was being prepared, or its wait for the bots ran out. Nothing was stopped, and the update before it is on record again. The page learns it by sending `closed_version`: `an-update-closed-itself` in `runs/check`, `refused-and-closed` and `that-one-was-closed` in `runs/update`. Every value: [Asking about an update that closed itself](owner-ssh-carrier.md#asking-about-an-update-that-closed-itself).
- **Which bots are up while a team starts.** `units` counts services and timers together, so it can't say "1 of 3 bots is up". The page learns it by sending `bots_version`: `update.bots` is then null or a list of the bots that this start or update brings up, in the order the computer takes them, each with a `state` of `up`, `not_yet` or `failed`: `a-start-before-its-bots-come-up`, `a-start-with-its-lead-up` and `a-start-that-left-a-bot-down` in `runs/check`. Null means "can't tell", never "none is up": say nothing of the bots then. "1 of 3" is the number of `up` over the length of the list. `fleet` and `bot` are short names: show what the start's card has beside them (`shown` beside `name` for a team a person put together, a member's `title` beside its `id` for the first team), and for a bot that no card names, as an update of a whole computer lists them, its short name. `up` is what the update saw when it started the bot or found it started, not a look at it now, so go by `presence` as soon as the page can read it. Every value, and how long a list fits: [Asking which bots are up](owner-ssh-carrier.md#asking-which-bots-are-up).
- **An update or a check** has a screen of its own on the website's page. `what-the-page-shows` in `runs/update` lists its states. After an update starts, the page looks again after 2, 4, 8 and 16 seconds, then every 5, and stops looking by itself after 10 minutes.
- **On the command line:** `host update status`, `host update apply` and `host update continue` match `check` and `update`, `fleet setup` starts a team, and `task permission approve` or `decline` answers an approval (`task permission show` gives what they need). `fleet stop`, with `--now` or `--cancel`, and `fleet start` match `run_team`. `config mission preview` and `recompose` match `mission`. No command matches `link` or `project`.

### Stopping a team and starting it again

`run_team` carries `{"fleet", "do"}`. `stop` lets every bot finish its step, the lead last; `stop_now` cuts them off;
`keep` takes back every stop that still waits; `start` brings up every bot that is down, the lead last. `runs/run-team`
has the cards, the answers and one whole exchange.

- **A stop's card is `stop_team`,** for `stop` and `stop_now`. It names every bot in the order they stop, with its `state`
  (`running`, `stopping` or `stopped`) and its `step`, `running`, `none` or `cant_tell` when the card was made. Count
  `cant_tell` as busy, and say that it couldn't be told.
- **`starting` on that card** is `true` while a start of the team is under way. The yes ends that start first, so say so.
  A bot that is `stopped` there may be about to come up.
- **The `decide` says how.** It carries `now` beside the usual fields: `false` lets the bots finish their step, `true`
  cuts them off. So one card can offer both. Where the card's own `now` is `true` it offers only that, and a yes with
  `false` is refused.
- **There is no card when nothing is left to approve.** The answer then says how the team stands. `keep` never has one,
  and a stop always has one while the team is being started.
- **The answer is how the team stands at that moment:** `team_stopping` while any bot isn't down, `team_stopped` only when
  all are. A bot is `stopped`, `stopping` with what it `waits_for`, `running`, or `failed`: this try didn't prove it down
  (`a-bot-cannot-be-stopped`). Whether the computer tries again by itself is not in the answer: it does while `presence`
  has the bot `stopping`. After `keep` it is `team_kept`, and a bot is `kept`, `begun` (it is being stopped right now),
  `stopped` (it was down already and stays so), `running` (it had no stop) or `failed`.
- **The whole team's stop is written down before any bot is touched,** and the computer goes on with it by itself. After a
  yes, only a result, `preview_lapsed` and `not_recorded` say what became of it. Any other ending, `cancelled` and a line
  that broke included, says nothing: send the same `do` again. That only reads and tries nothing itself, so go by
  `stopping_looked_at` in `presence` to see that the computer still looks after the stop.
- **A start's card is `start_again`.** It names every bot with its `state`, which here can also be `down`: no session
  answers, and nobody stopped it. Its `decide` carries no `now`. The answer is `team_starting` as soon as the computer has
  handed the start to a process of its own. That process is made to go on without the page; no real computer has shown it
  yet. `presence` shows each bot come up.
- **A start under way** answers `team_starting` again with no card. A stop of that team wins over it: the computer writes
  the whole team's stop down, ends the start as Ctrl-C would, and stops every bot, the one that was just coming up too
  (`a-stop-while-it-starts`). That bot often answers `stopping` first. If the start doesn't end within a few
  seconds, the answer is `team_stopping`, also when every bot in it is `stopped`: one may still come up. The computer goes
  on by itself with each stop that is still on record, and another `stop` tries once more to end the start. A start of
  another team is refused as `starting`: one lock guards every start on a computer.
- **A start ends** when every bot is up or has failed. The bots come up together, and one that fails holds none of the
  others up. (On a Mac they come up one after the other, and the start ends at the first one that doesn't.) A bot can also
  stay down because another command changes a bot of that computer at that moment. Nothing says why, so go by `presence`. The next `start` then has a
  card again, which shows who is up and who isn't, and starts the rest; or it answers `team_running` when every bot's
  window answers. A bot that waits at one of Claude's first screens counts as up there. A line that broke: send `start`
  again.
- **Refused,** beside `not_here`, `not_started` and `setup_denied`: `no_team`; `busy` while an update hasn't ended;
  `starting` for a start while another team is being started, as above; `not_handed_over` when a start couldn't get its process, and then
  nothing was started; `none_waiting` for a `keep` with nothing to take back; `preview_lapsed` when something changed
  before the yes, and `not_recorded` when the stop couldn't be written down. Neither of the last two stopped or started anything; a
  stop that waited before still waits. While an update hasn't ended, most starts are refused before that:
  `use_full_guide` for a start with no binding, `installation_changed` once the update has moved the computer on. An
  update that stopped halfway is `busy` until somebody finishes it; `fleet stop` in a terminal still works.
- **An older version** doesn't know `run_team` and refuses the start as `invalid_request`.

### Changing a team or a bot

`settings` carries `{"fleet", "target", "set"}`, and everything in `set` changes together, with one yes and one restart.
`runs/settings` has the card, the endings, and what `overview` says while a change runs, after it, and after one that
could not start.

| In `set` | Of | Is |
| --- | --- | --- |
| `mission` | a team, a bot | one paragraph, up to 2,000 characters; a bot's is its job |
| `name` | a team, a bot | what people see: up to 60 characters for a team and 40 for a bot, by the rules of [a team a person put together](#a-team-a-person-put-together); commands, files and messages between bots keep the short name |
| `voice` | a bot | one of the voices a team can be put together with, or null for none |
| `model` | a bot | `haiku`, `sonnet`, `opus` or `fable` |

- **The card is `change_settings`.** `changes` has each field that changes, with `old` and `new`. What is set so already
  is left out. `old` is "" for no mission and null for no name, voice or model; a mission's is cut to 2,000 characters when its
  `more` is true. A voice that isn't one of ours, or a model with another name, comes as the team file has it, and a bot
  without a model of its own has its team's. Check that every `new` is what the person asked for, a name without the spaces at its ends.
- **`bots` on the card are those that restart,** this team's first, each with its `fleet` and its `step`: `running`,
  `none` or `cant_tell`. A bot restarts when the change writes any of its files anew: for a bot's mission or voice that is
  the bot itself, for its model also the lead, whose instructions name every bot's model, and for a team's mission, or a
  name of the team or of one of its bots, every bot of that team. So does one that runs with a key, a setting or a Claude Code older than what is there now, and one
  that the computer can't tell this of. All others keep running. A bot somebody stopped isn't in the list and stays
  stopped, also when the change is about it: then the change holds from its next start. One that is down though nobody
  stopped it is in the list if the change reaches it. The list can be empty while bots run.
- **What a bot may do stays.** Its rights, its tools and its hooks are compared, and so is how it starts, apart from the
  model. A change that would touch them is refused.
- **The answer is `settings_changing`** with a `request_id`, as soon as the computer has taken the change on. It then waits
  until every bot that restarts has finished its step. Until all are back, an approval, a stop or another change is refused as `busy`.
- **Go by `overview`.** A team's `mission` is the saved one: "" for none, null when nobody can tell. `settings_change` is
  the last change of the team or of one of its bots, with its `request_id`, its `target` and `set`: `changing`,
  `done`, `refused` or `failed`. It is null once another update has taken its place, and beside a `mission` that is null. `refused` means that nothing was
  stopped or changed; `busy` names the bots that were at work for the whole wait. It is empty when something else ended the
  change, like a command of a bot that keeps running, which went on for too long. The same can be sent again.
  `failed` means that its run ended before it was through, or that a bot isn't well after it: the computer takes no other
  change before `host update continue`. Which bots are back is in `presence`. A mission changed with
  `claudlobby config mission` shows here too.
- **Refused before the card,** beside `not_here`, `not_started` and `setup_denied`: `no_team`; `busy` while an update
  hasn't ended; `goal_unsent`; `mission_text` for anything but one paragraph that can be seen, with nothing but
  plain spaces at its ends; `team_file_edited` when the team file has changes that were never applied; `no_bot`;
  `name_text` for a name that is too long or doesn't read as one; `name_reads_as_person` for a bot called like the person;
  `same_name` when another team there, or another bot of the team, is called so or has it as its short name;
  `already_set` when nothing is left to change, also when only the spaces at a mission's ends differ; `not_editable` when
  it can only be changed on the computer, or would change nothing about the bot; `too_many_bots` for more than 64.
- **The form is checked with the start.** An unknown field or value, `voice` or `model` for a team, nothing in `set`, an
  empty text, or a mission over 2,000 Unicode code points (an emoji can be several, and JavaScript's `length` counts
  differently) refuses the whole start as `invalid_request`.
- **Refused after it:** `preview_lapsed` when something changed since the card, as when another bot runs now that would
  restart too; `goal_unsent` or `already_set` when that came about since; `busy` when an update began; `needs_update` when
  the change was refused twice in a row because something else on that computer isn't in use yet: `host update apply`
  puts it in use. Nothing was changed. `change_unconfirmed` says that the computer took the change on and nobody can say
  more: go by `overview`.
- **Longer lines:** this start may be 32,768 bytes, and its card 131,072.
- **An older version** names every bot of the computer in `bots`, because it restarts them all. One before it doesn't know
  `settings` and refuses the start as `invalid_request`. Its `overview` has no `settings_change`. Some take `mission` with `{"fleet", "target", "text"}` in its place, and have `mission_change`.

### One more bot for a team

`add_bot` carries `{"fleet", "bot"}`, and `project` where the person names the team's first one: one bot for a team that runs
already, with one yes and one restart. `runs/add-bot` has the card, the endings, and what `overview` says while the bot joins,
after it, and after one that could not start.

- **Which teams take one:** `takes_bot` in `overview` is `yes`, or says why not. `needs_lead`: one bot by itself that would
  have to stop doing its own work to lead another, so the only one it takes is a bot that is made to lead (below); a chief of
  staff by itself takes any, and so does a bot that is made to lead. `telegram`: the same, but it is connected to a chat, which
  would stay with it. `one_job`: its bots all work on one thing, and aren't told how to share several jobs; the website team as
  it is shipped takes one. `made_another_way`: a bot of it wasn't chosen in the workspace. `full`: it has 16 bots. Null when
  nobody can tell.
- **The bot** is chosen as for [a team a person put together](#a-team-a-person-put-together) and has every field but `id`:
  `from` (one of the bots that can be added one by one, the marks that begin with `cast.`), `name`, `voice`, `model`, and
  `job`, which is "" for every bot but `cast.nova`. The computer gives it a short name that no bot of the team ever had. It
  comes out as if it had been on the team from the start, and gets the team's projects.
- **A team that begins to share its work:** with that bot, a bot that works alone and the website team as it is
  shipped get the rules for a team with several jobs, and everybody's instructions change. The team comes out as if the
  bot had been there from the start; what the person called or chose stays. The bot that leads puts the project's
  changes to the person and changes no files there itself.
- **The first other bot of one that does its own work** (`needs_lead`) is `cast.dee`, and leads the team from the first moment.
  The other one goes on with its work and its open tasks, and gives up what only a lead does. On the card, `lead` is then the
  new bot itself and `others` has the one that was alone, with what it may do more or no longer. An approval that it was given,
  didn't use and can't use from then on, one to put a change into the project above all, is named there too: the new lead asks
  for it anew. One for another step of a task that the bot goes on with stays good, and isn't named. The new lead is told how
  much work is open, and doesn't greet the person.
- **The first project** comes with the first other bot of a team that has none: a new, empty one on the computer, called as
  `project` says, or else like the team. The form is a project's name, as in [Changing a team's projects](#changing-a-teams-projects). It is
  made after the yes and before anything stops, so it stays when the bot can't join, and the next try uses it. `project` means
  nothing for a team that gets none.
- **The card is `add_bot`,** made from the finished team. `bot` is one row as on the card of a new team. Check that `fleet`
  and the bot's `from`, `shown`, `voice` and `model` are what the person asked for, and `job` where `own_job` is true.
  `can`, `asks_first` and `connected` are about this bot alone; `nobody_checks` and `nobody_changes` about the whole team with
  it. `others` has each bot that may do more or less from then on, with what, in `can` and `no_longer`: the team's `lead`, who
  may start, stop and look after the new one, or the bot that worked alone, where the new one leads. `leads` is what the
  lead does from then on, and is empty when that stays as it is. `project` is the first project that the team gets, with its
  `name` and `origin`, or null. `bots` are those that restart, every bot of the computer that nobody stopped, each with its
  `fleet` and its `step`, as on [a change of a team's card](#changing-a-team-or-a-bot).
- **What the others may do** is compared before and after, and so are their hooks and how they start. A change refuses when
  the card would have no words for a difference. Two kinds of rules that only close something aren't on it: each of them
  gets the new bot's own folder closed to it, and with a first project the lead, and a bot that worked alone and is led from
  then on, get those that every bot with a project has, which keep the project itself to its copies and to the merges the
  person approves. The bot that is led from then on also gets those that keep merges to the lead. In a team that shares its
  work already, each of them is also told what people call the new one. Nothing else that a bot other than the lead is told
  there may differ.
- **A team's file can give its bots more** than a team made in the workspace has: a connection, a hook, a plugin or another
  rule that allows something. The card has no words for that either, so such a team refuses with `permissions`, though
  `takes_bot` is `yes`. `claudlobby bot add` on the computer takes the bot. `team_file_differs`, below, can come with `yes` too.
- **The answer is `bot_joining`** with a `request_id`, and the computer then does as after a change of the team itself.
  Nothing of the bot is there before the others have stopped. Stopping the team while it still waits for them doesn't take the
  new bot back: it starts, and the others stay stopped.
- **Go by `overview`.** A team's `bot_change` is the last bot that joined it, with the `request_id`, its short name in `bot`,
  the `name` that people see, the `project` that came with it or null, and `state` and `busy` as in `settings_change`.
- **Refused before the card,** beside `not_here`, `not_started` and `setup_denied`: `no_team`, `busy`, `goal_unsent`,
  `team_file_edited`, `name_text`, `name_reads_as_person`, `same_name` and `too_many_bots` as for a change of a team;
  `team_stopped` when the team's lead doesn't run; the reason in `takes_bot`, but `works_alone` instead of `needs_lead`, for a
  bot that isn't made to lead; `request_waits` while a request of the bot that works alone waits for the person's answer, which
  nobody could use afterwards, and `unreadable` when what it asked for can't be read in time; `job_text` for a job that is missing, over 300
  characters or not one paragraph that can be seen; `bot_waiting` while a bot waits for a Claude usage limit and
  `bot_signed_out` while one is signed out of Claude, because it could not come back; `recording_off`, `telegram`,
  `permissions` and `not_editable` when the team's file or settings need somebody at the computer; for a first project
  `project_exists`, `project_unavailable`, `copy_differs` and `unreadable` as for a new project.
- **`team_file_differs`** is refused before the card too, when a place that has to change holds something of its own: somebody
  wrote it, or an earlier version did. Its `data` has the `bot`, or null for the whole team, and the `place` in the team's file.
  A comment anywhere in the file is such a place (`comments`), because the file is written anew.
- **The form is checked with the start,** as for a change of a team: every field is there, `from` is one of those marks, and
  `name` isn't empty.
- **Refused after it:** `preview_lapsed`, also when the lead was stopped since, or the bot that works alone was given another
  approval; `request_waits` when it asked for one, and `unreadable` when that can't be read in time; `goal_unsent`, `busy`,
  `bot_waiting`, `bot_signed_out`, `needs_update` and `change_unconfirmed` as there, and for a first project `project_unavailable`,
  `copy_differs` and `unreadable`. Once that project was made, `ready_` stands before each of them but `change_unconfirmed`, as
  for a new project.
- **Not checked:** whether the computer has the memory for one more bot. An idle one took about 300 MB on a small computer.
- **Longer lines:** as for a change of a team.
- **An older version** doesn't know `add_bot` and refuses the start as `invalid_request`. Its `overview` has no `takes_bot`.

### Who runs a team

`set_lead` carries `{"fleet", "lead"}`: the bot that runs the team from then on, with one yes and one restart. `runs/set-lead` has
the card, the endings, and what `overview` says while the team changes hands and after it.

- **Which teams can:** `takes_lead` in `overview` is `yes`, or says why not. `one_bot`: it has only one. `made_another_way`: a bot
  of it wasn't chosen in the workspace, or its bots work together as no team from there does. `telegram`: the bot that runs
  it is connected to a chat, which would stay with that bot. Null when nobody can tell. Any bot of a team that says `yes` can lead,
  unless the card has no words for what the team's file gives (`permissions`, below).
- **The two bots change places.** The new lead hands out the work, talks to the person and puts the project's changes to them, and
  stops doing its own job. The one that led does the job it was chosen for. The team comes out as if it had been made with this lead.
  What the person called or chose stays with each bot, and so do its folder, its conversation and its open tasks. The
  others only learn whom they report to.
- **The card is `set_lead`,** made from the finished team. Check that `fleet` and `lead` are what the person asked for. `leads` is
  what the lead does from then on, and `was` the one that led, as one row of the card of a new team, with its own job.
  `others` has these two bots, with what each may do more in `can` and what no longer in `no_longer`; show both lists whole.
  `nobody_checks` and `nobody_changes` are about the whole team with this lead. `open` counts the team's open tasks: `all` of
  them, and those that the new `lead` and the one that `was` it have now. `bots` are those that restart, as on
  [a change of a team's card](#changing-a-team-or-a-bot).
- **`again`** has the titles of the tasks for which the person approved something that nobody used yet and that the new lead has to
  ask for anew: at most 10, and `again_more` says how many more there are. The other way round, an earlier approval that the new
  lead didn't use, and that counts again once it leads, is one more line in its `can`, with the title of the task.
- **What the bots may do** is compared before and after, and so are their hooks and how they start. Every rule that a bot gains or
  loses belongs to one line of the card, and one that belongs to none refuses the change with `permissions`. So does a team
  whose file gives any of its bots more than a team made in the workspace has, connects one to a chat or starts it in another
  way, though `takes_lead` is `yes`.
- **The answer is `lead_changing`** with a `request_id`, and the computer then does as after a change of the team itself. Each of the
  two bots reads one line about it once it is back, when it can be told. A message that waits for a bot goes in whoever leads by then.
- **Go by `overview`.** A team's `lead_change` is the last one, with the `request_id`, the bot that runs the team from then on in
  `lead`, the one before in `was`, and `state` and `busy` as in `settings_change`. After `done` the one in `lead` runs the team, after
  `refused` still the one in `was`. While it is `changing`, and after `failed`, it may be either: go by `manager` in `inventory`.
- **Refused before the card,** beside `not_here`, `not_started` and `setup_denied`: `no_team`, `busy`, `goal_unsent`,
  `team_file_edited` and `too_many_bots` as for a change of a team; the reason in `takes_lead`; `no_bot` and `already_set`;
  `bot_waiting` while the new lead waits for a Claude usage limit and `bot_signed_out` while it is signed out of Claude;
  `team_file_differs` with its `bot` and `place`, as for one more bot; `permissions`; `not_editable`; `bot_stopped` when the new
  lead doesn't run, whether somebody stopped it or it went down by itself; `request_waits` while a request of the bot that
  leads waits for the person's answer, with the `task_title` in its `data`; and `unreadable` when the team's tasks and requests
  can't all be read.
- **Refused after it:** `preview_lapsed`, also when the new lead went down since or something was approved that the
  card doesn't name; `request_waits` and `unreadable` as above; `goal_unsent`, `busy`, `bot_waiting`, `bot_signed_out`, `needs_update`
  and `change_unconfirmed` as for a change of a team.
- **A bot that was stopped** stays stopped, also the one that led.
- **Longer lines:** as for a change of a team.
- **An older version** doesn't know `set_lead` and refuses the start as `invalid_request`. Its `overview` has no `takes_lead`.

### A bot leaves a team

`take_off` carries `{"fleet", "bot"}`: one bot leaves a team whose bots are all stopped, with one yes. `runs/take-off` has the card,
the endings, and what `overview` says while the bot leaves and after it.

- **Which teams can:** `takes_off` in `overview` is `yes`, or says why not. `one_bot`: it has only one. `two_bots`: the bot that runs
  the team would be alone then. `made_another_way`: a bot of it wasn't chosen in the workspace, or its bots work together as no team
  from there does. Null when nobody can tell. In a team that says `yes` every bot but the one that runs it can leave, unless the card
  has no words for what the team's file gives (`permissions`, below). The bot that runs a team leaves once another one does
  ([Who runs a team](#who-runs-a-team)), which needs a team that runs: start it, change who runs it, stop it.
- **The team is stopped before, and stays stopped.** Every bot of it is stopped and has no session left. Until the change is through
  `claudlobby bot start` and `fleet start` refuse for them, too. Somebody who starts one before the computer has begun keeps the bot
  on the team: the change ends as `refused`, and `busy` names who runs.
- **What stays on the computer:** the bot's folder, as it is, and its own keys that are files, in a place of their own under
  `state/left`. Nothing is deleted, and no key is ended at its service. No page can bring the bot back yet. A new bot never gets its
  short name.
- **Its open tasks stay open.** The brief of the team's lead says which ones a bot has that isn't on the team any more, and how
  to hand them out again. A lead that picks up its earlier conversation, as after most starts, is told once in its session, soon
  after the team runs again, how many they are. A message that waits for the bot ends, and its sender is told.
- **The card is `take_off`,** made from the finished team. Check that `fleet` and the bot's `name` are what the person asked for.
  `bot` is one row as on the card of a new team, and `lead` the bot that runs the team. `nobody_checks` and `nobody_changes` are
  true only when this bot was the last one that did it; false doesn't say that somebody still does.
  `others` has each bot that may do more or no longer from then on, in `can` and `no_longer`: it is empty
  for the teams that the workspace makes, where only the rules about this one bot go with it. `open` counts its open tasks.
  `projects` are those that it has a copy of: what it did there that isn't merged yet stays in its folder, whether or not it pushed it. `keys` is true
  when it has keys of its own; they work at their service until the person ends them there. `bots` are those of other teams that restart,
  as on [a change of a team's card](#changing-a-team-or-a-bot), mostly none.
- **`taken_back`** has the titles of the tasks for which the person approved something for this bot that nobody used yet: at most 10,
  and `taken_back_more` says how many more there are. With `takes_back` true these approvals are taken back in the person's name, as a
  part of the same yes and before the change is `done`. When it is false, the computer has no name to do that in, and they stay as they are.
- **The answer is `bot_leaving`** with a `request_id`.
- **Go by `overview`.** A team's `off_change` is the last bot that left it, with the `request_id`, its short name in `bot`, the `name` that
  people see, `state` and `busy` as in `settings_change`, and `folder`: true once its folder is in that place, false when the folder
  was gone already, and null before. After `done` the bot is off the team, after `refused` still on it. While it is `changing`, and after
  `failed`, the team can't be started: `claudlobby host update continue` on the computer goes on with it.
- **Refused before the card,** beside `not_here`, `not_started` and `setup_denied`: `no_team`, `busy`, `goal_unsent`,
  `team_file_edited` and `too_many_bots` as for a change of a team; `no_bot`, also for a bot that has left already; the reason in `takes_off`; `runs_team`
  for the bot that runs the team; `telegram` for one that is connected to a chat; `team_file_differs` with its `bot` and `place`, as for one more bot;
  `permissions` when the file gives a bot more than a team made in the workspace has; `not_editable` when the bot's folder can't be moved as
  it is; `needs_update` when a bot on the computer hasn't had its files from this version yet; `team_runs` while a bot of the team
  isn't stopped, and `still_stopping` while one still has its session; `request_waits` while a request of this bot waits for the
  person's answer, with the `task_title` in its `data`; and `unreadable` when the team's tasks and requests can't all be read.
- **Refused after it:** `preview_lapsed`, also when something was approved for the bot that the card doesn't name; `team_runs`,
  `still_stopping`, `request_waits` and `unreadable` as above; `goal_unsent`, `busy`, `needs_update` and `change_unconfirmed` as for a change
  of a team.
- **Not told:** whether the bot put work on a branch that nobody has merged. The records don't have that.
- **Longer lines:** as for a change of a team.
- **An older version** doesn't know `take_off` and refuses the start as `invalid_request`. Its `overview` has no `takes_off`.

### Changing a team's projects

`project` carries `{"intent", "fleet", "name"}`, one project at a time. `runs/project` has the card and the endings.

- **The card is named after the intent.** It has the project's `name` and `origin`, the team's `projects` after the change,
  and `bots`: those that restart, every bot of the computer that nobody stopped, each with its `fleet` and its `step`, as on
  [a change of a team's card](#changing-a-team-or-a-bot). Check that `name` and `fleet` are what the
  person asked for.
- **What can be added:** `setup/projects` lists in `local` the repositories in `~/claudfather-projects` that a team can be
  given, and `add_project` takes one of them; `new_project` takes a name that is still free. A team keeps at least one
  project, and one without any can't get its first here (`not_a_project_team`).
- **The answer is `projects_changing`** with a `request_id`, and the computer then does as after a change of the team itself.
- **Go by `overview`.** A team's `projects_change` is the last change of its projects, with its `request_id`, its `name`,
  `does` (`add`, also for a new one, or `remove`), and `state` and `busy` as in `settings_change`. In `setup/projects`,
  `change` has the `request_id`, `state` and `busy`, with a `line` for `failed`; its `state` is `none` without a change and
  `unknown` where `overview` has null for the team's `mission` too.
- **Refused after it:** as after that card, and `copy_differs`, `project_in_use`, `project_unavailable`, `unreadable`,
  `goal_unsent` or `needs_update`. With `ready_` before the word a new repository is made, or an added one prepared, and the
  team's projects are as they were. `change_unconfirmed` never has it.
- **An older version** has `restart` on the card in place of `bots`, and the card lapses after 5 minutes. It has no
  `projects_change` in `overview` and no `busy` in `setup/projects`.

### A team a person put together

`start_team` with `choices` and `team_id` starts it as the computer's first team. `runs/choices` has the card, the endings
and every code the choices can be refused with.

- **Offer Start only while `state` has `team.choices`,** and it is at least the `form` you send. A computer that leaves it
  out is older: offer its update instead. The number is the highest form it can start, so it can start every form up to
  that one, and a later form needs no new key.
- **`runs_as` says which account the bots' commands run in,** always with these three keys. `account` is its name: 1 to
  32 of the characters `A-Z a-z 0-9 . _ -`, or null for any other name, which the computer never cuts or rewrites.
  `team_account` is true only when the root step of the website's setup notes that it prepared this account as the bots'
  own, and `account` is then `claudlobby`; a computer set up by hand has false, whatever the account is called.
  `administrator` is `not_seen` unless the account is in an administrator group; then it is `free` when the account acts
  as administrator without a password, so a bot could, and `password` when it needs its password. The computer asks only
  about an account in such a group, so rights that a rule gives an account by its name alone read `not_seen`.
- **No value of `runs_as` means that an account has no administrator rights,** and a page never says so, nor that an
  account was set up without them. The computer can't see that without root. Where `team_account` is true, a page may
  say what the setup did: it made this account the bots' own, made sure it is in no group but its own and found no
  sudo rule that names it. That was one look at setup: a rule that reaches the account another way (for
  everybody, by its number, through an alias), or a later one, doesn't show in it.
- **The first line of `can` says it in a sentence that is true on every computer:** "Run commands on this computer as
  NAME.", with "account number N" in place of the name where `account` is null. After it comes nothing, or ", which has
  administrator rights without a password", or ", which has administrator rights behind its password". The card of
  [one more bot](#one-more-bot-for-a-team) has `runs_as` and this line too. An older computer has no `runs_as`.
- **A yes to a team's start stands on the `runs_as` its card showed.** The computer doesn't look at the account again
  for it.
- **Form 2 asks for answers too.** It is form 1 with `"answers": true`, and no other value. The card then has `answers:
  true`: say before the yes that the person can write to the team's bots and answer their questions from here. The one yes
  allows both under the card's name, or neither. It approves nothing: a merge or another request keeps its own card. Form
  1, a goal and `{}` never ask for it: a start of theirs has no such field on its card and allows messages alone. A start
  that is finished later, by `{}` or another version too, allows only what its own card said, and the `finish_team` card
  has `answers` as that one did. When messages are allowed under another name already, or only answers are, the start
  allows neither and leaves that permission as it is. When messages are allowed under the card's name and answers under
  another, both stay as they are.
- **The computer checks everything again** and never puts something else in place. A refusal has `code` and, where it can
  name them, `field`, `bot` (the mark from the choices) and `team`. It never repeats what the person typed.
- **The card is the finished team,** made from its file. Show all of it. `name` is what the computer calls something, `shown`
  what the person typed. The yes covers the card, the file and what the computer was like; when anything of that changed, the
  run ends as `preview_lapsed` and a new press brings a new card. (Every first start says `preview_lapsed`; a team or a bot
  added later says `plan_changed` for the same thing.) On the computer it stays open for as long as the run may
  last, 30 minutes; the website's page has to leave it open that long too.
- **The mission is not a message.** Nothing is sent for the person. The lead greets them and asks what to do first.
- **The person can write before every bot is up.** `context` can answer 200 while `team.start.state` still reads
  `launching`: the computer allows messages as soon as the lead is up, and the lead's greeting can arrive then. While
  it reads `launching`, write only to the lead, or to a bot that `presence` shows up. `failed` can come with messages
  allowed (a bot did not come up after the lead was let in) or not (the lead never came up). The Permission paragraph
  under [Actions](#actions) has the rest.
- **Asked twice:** a `team_id` whose start still stands ends as `already_started`, before the choices are looked at. So the same
  id with other choices says it too, and nothing is written. It has the `team` and where its `start` is: `launching`,
  `running` or `unfinished`. With a new `team_id`, another first team answers `busy` while it launches, `team_exists` once it
  runs, and `earlier_start_unfinished` when it waits for its finish. A `team` run with `{}` finishes either. A start that
  failed ends as `team_start_failed`, whoever asks, except as below.
- **A start that was cut off** stands in nobody's way, as after a start with a goal: `none` with a `line` is cleared by the next
  start. `failed` with `kept_file` needs `again: true` beside `choices` and `team_id`, and the same id may be used. The
  card then has `kept_file` too. The team can have the same name again while its folder holds nothing else.
- **Longer lines:** this start and this card may each be 131,072 bytes. The largest team is about 74,000, so the website's page has to take more than it does today.

### Claude's sign-in over the run

A `link` run whose start says `link_claude: "signin"` needs no session: after the yes it sends Claude's link, takes the
code and answers `claude_linked`. `signin_replace` is the same for a new sign-in in place of the saved one. `runs/signin` has
every line of it, and the [website boundary](website-boundary.md#a-sign-in-over-the-run-itself) says what each means.
For a screen:

- **Say who it is for:** the owner, the workspace and the website user the card names. The computer doesn't check which person is
  on the line, so promise no more.
- **Stop is the `cancel` line,** at any moment. Closing the page stops only a sign-in that has no code yet.
- **When the line breaks after a code,** say "Checking what the computer did" and ask with the next press:
  `already_linked` means it worked, and otherwise the card's `earlier` says what is known.
- **Another try** needs no new yes while the run says `signin_ended`: send `new_code`. Every other ending needs a new run.
- **An older computer** answers `invalid_request`, or `revision_differs` where the page's own version is newer: update it first.

## Before a computer has started

The first setup is older than any session, so none of the doors above is open yet. The person says yes to a plan or a
card, and every field of it says what the yes is for. Two files have them all:

- `setup/root`: the plans of the system step, which runs as root. Ubuntu's package lists, the packages with the bots' account and its services, and the private Tailscale address.
- `runs/computer`: the cards of the computer guide after it, in order: `prepare_directories`, `initialize_owner`, `pair_owner`, `initialize_link_storage`, `bind_workspace` and `start_workspace`. One that is done isn't asked again. Two stops have codes of their own: `workspace_link_differs` (the computer keeps a link that ended, that is from an earlier pairing or that belongs to another website: nothing was replaced) and `service_silent` (it is started, and its service doesn't answer: another start is no cure).

## Guesses

Most fields are records: somebody did something and it was written down. The ones below are worked out,
or are one look at something that moves. Every example file lists its own under `guesses`.

| Field | What it really is |
| --- | --- |
| `presence`, and the counts made from it | The last heartbeat, a look at the terminal, what Claude answered the bot last and, for a bot that isn't running, the computer's record of a stop. |
| `team.start.live` | A look at the terminals: `up` when one of the team's is. `team.start.down` names the bots found down, also then. A look that timed out reads the same as a bot that is down. `team.start.state: running` only means the start finished. |
| `update.bots[].state` in a check | What the start or update wrote down when it had started the bot, or found it started: `up` means it saw the bot ready then, not that the bot is up now. It stays as it ended until another update is on record. The bots are written down one after the other, so one that is ready early reads `not_yet` until the ones ahead of it are through. |
| `provider.state` | `linked`: a sign-in line is saved, and the computer knows of no bot that started with it and was refused. Claude may still turn it down at the next message, and a team folder nobody can open hides every refusal here. `signed_out`: a bot that started with it was refused, and no other bot's running session has used a tool on it since; a stopped bot counts too. `signed_out_since` says when. It reads `linked` again once a new one is saved, or while another bot's running session has used a tool on this one since; it can read `signed_out` again after that bot restarts, until its next tool call. Here `signed_out_since` is left out in every other state; in `presence` it is null. |
| `attention`, `attention_reason`, `stale_tier`, `overdue` | Rules over times. Only `escalated` and `permission_pending` wait for the person. A request nobody can approve any more, because its task ended or moved on, no longer counts. |
| `default` team | The one with the newest message, or the first by name. Nobody chose it. |
| `delivery` | Sent and received words compared. `unconfirmed` is missing proof. |
| a thread's task | Found by following replies back. |
| busy percentages, `idle_since` | Added up from heartbeats. `idle_since` is null unless the last one was idle. |
| `review.verdict` | Read off the first line of a checker's newest report that names this commit. Of several checkers the one that asks for changes goes first, else the newest. On an approval card the bot that asks for the merge never counts. |
| `copies` | A look at the bot's own folder, at that moment. |
| `bots` counts | They include names nobody declared. |
| `answerable` | Whether a card could be shown when asked, true or false. The answer run checks again. |
| `computer: not_started` | "Can't tell" when `teams` is null or `team.start.state` is `unknown`: never send the person to setup on it then. |

**Signed out of Claude.** `signed_out_since` is when Claude first refused the bot, in UTC. It is null for every other
`presence`, and also when the time can't be read. A bot learns of it only when it is sent something, so an idle bot whose
sign-in has ended is `idle` until then. It ends by itself after the bot's next turn that works. An account that reached
its limit is not signed out: it is never `signed_out`.

**In the middle of a step.** `step` in `presence` is `running`, `none` or `cant_tell`, from the bot's own marks and a look
at its screen a few seconds old, so it can differ from `presence`, which follows a heartbeat that can be minutes old.
`running` means its marks say a step is open. `none` takes both: the last step is marked ended, and a screen seen after
that shows an empty box and no step running. A bot stopped on purpose is `none` too. Everything else is `cant_tell`: also
a bot that is `down`, whose look may only have failed, and one with typed text or a menu on its screen. Count the
`cant_tell` bots apart, and say "nobody is in the middle of a step" only when every bot is `none`. A command or a helper
the bot left running in the background doesn't count here. If somebody pressed Escape in the bot's own window, it reads
`running` until its next step ends. A bot interrupted by command reads `cant_tell` until its next step ends. One that shows
a suggested prompt in its box reads `cant_tell` too. A computer that doesn't send the field can't tell.

`step_input_at` is when input last reached the open step, by the computer's clock, in UTC with milliseconds, whoever or
whatever it came from: a person, another bot or the computer itself. It is null unless `step` is `running`, and also when
the newest input belongs to a step that is over or the time can't be right. It says neither which message that was nor
that the bot answers it. So say that a bot is writing to somebody only while its step is `running`, their message was
sent before that time and has reached the bot, and the bot hasn't answered it. With null, or without the field, say
nothing.

**Stopped or crashed.** `stopped_since` is the time in UTC and `stopped_by` is the computer's own name for whoever
asked, such as `operator` or `bot:web-app/lead`: never show it as a person's name. Both are null unless `presence` is
`stopped`. A bot whose stop is only half done, or that was started again since, is `down` when it isn't running. When the
record of the stop can't be read, or the computer can't tell whether the stop finished, `presence` is `unknown` and `live`
is `down`. Each bot is in one of the `counts`, so they add up to the number of bots, and `down` leaves the stopped ones
out. A team is stopped when every one of its bots is `stopped`. The reason somebody typed for a stop is left out on
purpose: it is private text, and `bot status` on the computer shows it.

**Stopping.** `bot stop` lets a bot finish its step first, and `bot stop --now` does not. While a stop waits, `presence`
stays what it is, `stopping` is `waiting`, and five fields say more: `stopping_since` and `stopping_by` (named as in
`stopped_by`), `stopping_waits_for`, `stopping_waits_on` (the program's name when that is a command left running, and
null when it isn't known) and `stopping_looked_at`, the last try. All six are null for every other bot. It waits as long
as it takes: show how long it has waited, with "Stop now" and "Keep running" (`bot stop --cancel`) beside it. The
computer tries again every minute, so when `stopping_looked_at` (or `stopping_since` while that is null) is more than
ten minutes old, say that nothing on the computer is finishing the stop. "Keep running" can come too late: then the
answer's `outcome` is `begun`, and only `bot start` brings the bot back. New messages to a stopping bot are refused.
When `stopping` is `unreadable`, a stop is on record that can't be read: nothing carries it out, the other five are
null, and messages are refused all the same, so say so and offer "Keep running" and "Stop now", which both clear it. A
step somebody cancelled by hand in the bot's own window counts as a step until the bot's next one ends, so offer "Stop
now" from the start. While an update replaces Claudlobby itself every command is refused, a stop too: nothing is
recorded, so offer the button again.

`fleet stop` does the same for a whole team, and its lead goes last. Until its team is down, the lead's
`stopping_waits_for` is `team`: such a lead still works and takes messages, so say "stops after its team". `fleet stop
--now` stops everybody at once. `fleet stop --cancel` takes back every stop in the team that still waits, one pressed
for a single bot too, and answers with an `outcome` for each bot: `kept`, `begun` and `stopped` (`fleet start` brings
these two back), `running` (it had no stop) or `refused` (a bot asked, and a person had pressed the stop). When a bot of
a stopping team is started, kept running or added, its lead keeps running too; the answer to that start or cancel names
it in `lead_kept`.

What a team works toward is `goals`, with the first page of `tasks` when one team is named: the goals that somebody
opened by name and that are still open, newest first. Each has its `id`, its `title` (300 characters), `by_alias` (who
set it), how many `tasks` it holds, how many of them are `done` (completed; a cancelled or failed one counts only among
its `tasks`) and `open_task_ids`. A goal closes by itself once every task in it has ended, also while the lead still
plans more. One that never got a task stays until somebody closes it: its lead, or a person with
`claudlobby workstream close ID --status abandoned`. `more_goals` says that there may be others: the read looks at the
100 newest goals, open or closed. `goals` is null when they can't be read, which isn't the same as none; the field is
missing on a second page, without a team, and from an earlier version. `tasks/ID` has the one `goal` that its task is
part of, with `id` and `title`: also once that goal is closed, and null for a task that is part of none. Only an
earlier version leaves it out.

No read here says how far one goal is. On the computer `claudlobby --json workstream show ID` does, with these fields
beside `workstream`:

- `tasks`: every task that has not ended and the 10 that ended last, or all of them with `--all`. Each has its
  `task_id`, its `title` (100 characters), the `group` it is shown in (`waiting`, `in_work`, `queued`, `unresolved` or
  `ended`), its `state`, `holder_alias`, `since`, `ended_at` and `ended_by_alias`. `since` is when its holder got it or,
  when nobody has it, when it was given back or admitted; it is null once the task has ended.
- `tasks[].waits_for_person`: what a person has to answer or allow. `kind` is `question`, with `question_id` and
  `question`, which is null when its words are not on record, or what the yes is for (`merge`, `deploy`, `spend` or
  `delete`), with `permission_id` and `target`. Both texts have 160 characters at most. `tasks[].requests_unread` is
  true when a request may be missing because it can't be read.
- `tasks[].pull_requests`: each `url` as it was recorded, and its `state`: `open`, `merged`, `closed_unmerged`, or
  `unknown` when GitHub doesn't say within 10 seconds. `tasks[].reports_unread` counts the reports that can't be read,
  so that a pull request may be missing. `tasks[].merges` has the `project`, `branch` and `commit` of each merge in a
  project that is kept on this computer.
- `counts`: how many `tasks` the goal has and how many are in each group. `left_out`: how many of the ended ones `tasks`
  doesn't have.

`refs` inside `workstream` stays empty: a link is recorded on a task's report, never on a goal.

`claudlobby --json project show KEY` says how a project stands, in `work` beside `project`. Its `state` is `read`, or
`unavailable` with only a `reason`. When it is `read`:

- `goals`: at most 5 open goals, those that wait for a person first, then by their newest progress. Each has its
  `workstream_id`, `title`, `next` step, `status`, `waiting_on` and `blocked_note` (null when it doesn't wait), how many
  `tasks` it holds in all and its `open_task_ids`.
- `tasks`: at most 10 open ones and the 3 that ended last, with the fields above. A pull request has only its `url`,
  because GitHub isn't asked.
- `counts` has `goals` and `goals_waiting`, those that wait for a person, beside the fields above. `left_out` says how
  many `goals`, `open` and `ended` tasks aren't shown. `open_without_project` counts the team's open tasks that belong
  to no project.

Three records are easy to misread. `expected_by` is the due time on record, and nothing says whether somebody
set it or the lead's setting filled it in at hand-out (24 hours unless changed); null is no due time.
`workstream_id` is on record; a task gets one of its own unless it joined another or was moved there, so read `goals`
and `goal` for what somebody set on purpose, and an old task can have none. `last_seen` in `org` is when the team's configuration was recorded, not when anybody was active.

Who leads a team is `manager`, on each bot in `inventory` and once in `equipment` and `org`: the bot its own team's file names,
which `plane registry --show TEAM` shows too. Null means that the team itself has no record that says so, and a computer that
was not updated leaves the field out: both are "not known", and nobody leads by a guess. It is a bare name, like
`reports_to`. Compare it with the name in the bot's `alias`, never with `short`, which is `team/name` in a read of several teams.

The name a person gave a team or a bot is `display_name`: a team's in `fleets`, `overview` and `org`, a bot's in `inventory`
and in the `crew` of `overview`. It is text to show, never an address: ask for a team or a bot by its `alias`. Null means that
no name is on record, and a computer that was not updated leaves the field out; then show the `alias`'s own name. Two teams or
two bots may share one.

`crew` lists the bots each team has on record now, for a screen that has only `overview` open. `bot` in it is a bare name, and
the bot's alias is `bot:TEAM/BOT`. `bots` also counts bots that were removed and those known only by a message, so don't
compare the two; an empty `crew` means that none is on record.

`brief`, on each assignment in `tasks/ID`, is what its bot is asked to do: the text of the message that brings it, to be shown
as it was written. It doesn't say that the message arrived; `instructions_state` on the current assignment does. Null means that
the whole text isn't on record, or that it didn't fit; the task's `title` still says what it is.

`host.version` in `overview` is the commit of Claudlobby that this computer runs, 40 or 64 hexadecimal digits, for a page that
offers an update. Null means that the computer doesn't know it, and one that was not updated leaves the field out: both are
"can't tell", never "up to date". The answer says nothing about newer versions; which one is offered is the page's to know.

`host.claude` in `overview` is how Claude is signed in on this computer: `state` and `can_replace` as `setup/state` tells them
in `provider`, for a page whose session can't ask that one. `can_replace` is always there, true or false. Null means that the
computer can't tell, and one that was not updated leaves the field out: both are "can't tell", never "linked". It doesn't say
which account it is, or how far a sign-in that is under way has come.

`made_from`, in `crew` and in `inventory`, is the offered bot that a person chose this one as: a mark to draw a face by, null
without one. Read no rule, permission or job from it, and treat an unknown one like none.

`merged_last`, on each project in `inventory`, is the last branch that this team merged into the project's `main` with
`claudlobby project merge`: `at`, `branch`, `task_id`, and `task_title`, cut after 300 letters and null when it isn't on record.
It is what was merged last, not what `main` holds now. Show it, and decide nothing by it. Null means that this computer has no
such merge to tell: there was none, branches are merged on GitHub, without this computer, or the newest record can't be read. So
don't say "nothing was merged yet"; where `repos` names a repository on GitHub (`owner/name`), say that what is merged there
can't be told here. When several teams share a project, each team's row has its own last merge.

`reports_to` is only what the bot's own file says, and a file need not say it: it is null for the manager and for a bot that
was given no line. So the manager answers to the person unless its `reports_to` names somebody, and any other bot without one
answers to the manager, although `org` lists it among the `roots`.

## Values a screen needs words for

The fields a screen is likely to branch on. How reads refuse and how a run ends are in the sections above. A
plain value is in the examples. One in *italics* is not: it comes from the code, and a screen needs words for it
too. `body_words`, `delivery_state` and every `line` are text to show, not values to branch on. Treat a value you don't know as "can't tell", never as an error.

| Field | Values |
| --- | --- |
| a task's `state` | `queued`, `assigned`, `active`, `blocked`, `completed`, `failed`, `cancelled`; *null* on a card in `tasks` whose records can't be made out, which then has only `task_id`, `state`, `resolved`, `issues`, `attention`, `attention_reason` and `current_assignment` |
| an assignment's `state` | `assigned`, `active`, `blocked`, `closed` |
| `attention_reason`, for the person | `escalated` (a question), `permission_pending` (an approval) |
| `attention_reason`, for information | `overdue`, `blocked_waiting`, *`permission_unavailable`* (not every approval can be read), *`send_failed`* (never while the instructions still wait), *`never_activated`* (sent, and the bot didn't start), *`nudged`* (pushed, and still quiet), *`stale_task`* (no word for hours) |
| a question's `cannot_answer` | null, `start_team_first`, *`not_proven`* (offer to send the bot a message instead) |
| a question's `state` in `tasks/ID` | `waiting`, `answered`, *`withdrawn`* (by `withdrawn_by`), *`passed`* (the task moved on; only a question asked before questions stayed), *`task_ended`* |
| an answer's `status` | `answered`, `already_answered`, `closed`, `not_found`, `not_proven`, `start_team_first`, `busy`, `unknown` |
| an answer's `notified` | true, false, `held`, `unknown`, `task_ended`, `cannot_send`, `access_removed` |
| an answer's `waits_for` | null, `bot`, `menu`, *`sign_in`*, *`input_box`*, *`typed_text`* |
| an answer's `via` | `website`, *`terminal`* |
| a refused answer's `code` | `answers_not_allowed`, `answer_too_long`, *`answer_empty`*, *`answer_not_allowed_characters`* |
| `stale_tier` | null, *`amber`*, *`red`*: how long a `stale_task` has been quiet |
| a message's `delivery` | `delivered`, `unconfirmed`, `truncated`, `altered`, or null when nothing was sent to a terminal |
| a task card's `delivery` | null, or *`message_id` and `integrity`*, which holds one of the values above |
| `instructions_state` of a `current_assignment`: how far its instructions got; the newest delivery counts | `none` (no delivery is on record), *`waits`* (nothing was typed yet; they go in by themselves once the bot is free), *`typed`* (typed, or perhaps typed, and nothing shows yet that they arrived), *`received`*, *`not_in`* (every attempt failed, or they arrived cut or altered), *null* (the record can't tell, or a person holds the assignment) |
| `delivery_state` | null, or ready words for a message's `delivery`: "Delivered", "sent, not yet confirmed", "ARRIVED ALTERED", "ARRIVED SHORT by 44 bytes", *"Waiting — teammate restarting"*, *"Waiting — until it is free"*. Branch on `delivery`. |
| a message's `recheck.state` | *`sent`*, *`not_sent`*, *`unknown`*; most messages have no `recheck` |
| a message's `report.state` | `captured`; *`withheld`*, *`truncated`*, *`legacy`*, *`invalid`*, *`unsupported`*: its words can't be shown, or only in part |
| `presence`'s `live` | `up`, `down`, *`sampling`* |
| `presence`'s `step` | `running`, `none`, `cant_tell` |
| a check-in's `action` | `ask`, `nothing`, *`dispatch`* |
| `host.version` in `overview` | a commit, *null*: can't tell |
| `host.claude` in `overview` | null: can't tell; or its `state`, which has the values of `provider.state` in `setup/state` |
| `live_poll` in `overview` | `ok`, *`degraded`*, *`unavailable`* |
| `checkins_state` in `channel` | `ok`, *`unavailable`*: the check-ins can't all be read |
| a change's `kind` in `equipment` | `updated`, *`deleted`*, *`recreated`* |
| a report's `status` | `progress`, `blocked`, `completed`, `failed` |
| `teams`, `team.requests_waiting` in `setup/state` | a number, or null: can't tell |
| a team's `attention`, `overdue` in `overview`, and the two in `totals` | a number; *null* when the team's task records can't be read, and `attention_reason` says so. A total is null while one team's number is |
| an issue's `code` in `tasks`, for what can't be read | *`unresolved_task`* (one task), *`unreadable_team`* (a whole team, named in `fleet`; its tasks come as cards with a null `state`). Asked for that team alone, `tasks` refuses with `unreadable` |
| `computer`, `helper.state` in `setup/state` | `not_started`, `started`; `asleep` (Claude is not linked, or the computer can't tell: read `provider.state`), `later` (one is saved) |
| `presence` | `working`, `idle`, `signed_out` (Claude refused its sign-in: a person has to sign in again), `stopped` (on purpose: normal), `down` (not running, and nobody stopped it: a problem), `unknown`, *`stale`*, *`sampling`* (not looked at yet) |
| `provider.state`, `provider.link` | `linked`, `not_linked`, `signed_out` (a sign-in is saved and Claude refused it: offer a new one), *`unknown`* (the settings file is there and can't be read: say you can't tell); `available`, `not_here` |
| `provider.signin.phase` | `approved` (no try yet, and `state` is null), `waiting`, `ended`; there is no `signin` without a link approval |
| a sign-in's `state` | `starting`, `waiting`, `connected`, `cancelled`, *`needs_attention`*, *`unknown`* |
| a key problem's `why` | `rejected`, *`lacks_permission`*, `missing`, *`other_value`* |
| a key's `place` | `computer`, `team`, *`bot`* |
| a key's `help.code` | `set_key`, `change_shared_file`, *`change_team_file`*, *`change_bot_file`*, *`sign_in_github`*, *`alert_chat`* |
| the `state` of a key in `others` | `works`, `no_answer`, `not_tested`, *`fails`* |
| a team's `hourly` in `keys` | true, false, *null*: can't tell |
| a key's `place` in `connectors` | `team`, `bot`; *`computer`*, *`installation`*, *`team_file`*, *`claude_settings`*; *null*: nothing gives it a value; `account` for Claude's sign-in |
| a key's `set` in `connectors` | true, *false*, *null*: can't tell |
| a key's `state` in `connectors` | `works`, `fails`, `never_tested`, *`no_answer`*, *`not_tested`*; null: it is not set, or the last tests can't be read |
| `runs_with` | `current`, `another`, `not_known`, *`none`*, *`not_running`*; null for an account |
| `github.state` in `connectors` | `not_linked`, `waits`, `linked_unused`, `in_use`, *null*: can't tell |
| `used_for[].kind` of a key in `other_keys` | `telegram`, *`tool`*, *`project`* |
| `what` and `why` in `cannot_tell` | `tool` with `unreadable`; *`connector`* with *`unreadable`*, *`not_read`*, *`not_found`* or *`not_a_name`*; *`key`* with *`not_a_name`*; *`last_tests`* and *`problems`* with *`unreadable`* or *`not_in_shape`*; *`github`* with *`partly_saved`* or *`unreadable`* |
| `service` in `sign_ins`, and `sign_in` of a bot in `refused` | `claude`, *`github`*; *`current`*, *`another`*, *`not_known`* |
| a job's `help.code` | `show_failed` |
| `stopping` | null, `waiting`, `unreadable` |
| `stopping_waits_for` | null, *`step`*, *`queued_message`*, *`background_command`*, *`compaction`*, *`unsent_message`* (a message sits in its box), *`unreadable_screen`*, *`other_command`* and *`update`* (it comes after them), *`failed_try`* (the last try to stop it did not work), *`team`* (a lead that stops after its team, and still takes messages). Null while a stop waits means nobody has looked yet, or that it is being stopped now. |
| a sign-in's `reason` | null, `effect_uncertain`, *`timeout`*, *`interrupted`*, *`service_stopped`*, *`provider_failed`*, *`child_quiet_unproven`*, *`credential_already_present`*, *`environment_link`* (`.env` is a link, or one file under two names: make it a file of its own), *`environment_changed`* (it changed while the sign-in was being saved, and nothing was saved), *`environment_busy`* (another program on the computer held it until the sign-in's time was up, and nothing was saved), *`environment_format`* (it holds a line that can't be read), *`new_signin_refused`* (Claude turned the new sign-in down, and the old one stays), *`new_signin_untested`* (no answer from Claude, and the old one stays), and more for a computer that isn't as it should be: word those by `state` |
| `team.state` in `setup/state` | `none`, `launch_unfinished` (a team is being set up, or that stopped before its end or can't be read), *`approved`* (the older guided setup only). A project change doesn't alter it. |
| `team.state` in `setup/team` | `not_started`; `team` is null once a team is being started, or an older guided setup has a plan |
| `team.choices` | `1`: the highest form of a person's own team this computer can start; left out by an older computer |
| `team.start.state` | `none`, `planning`, `planned`, `launching`, `goal_unsent`, `unfinished`, `running`, `failed`, `unknown` (it can't be read) |
| `team.start.bots[].why` | `waits_at_a_question` (one that Claude asks before its first use; a person answers it on that computer, and `line` says how), *`signed_out`* (Claude refused the sign-in: sign in again), `not_started`, *`other`* |
| `team.start.live` | `up`, `down` (also for a team stopped on purpose), *`sampling`*, *`unknown`* |
| `team.start.down` | the names of the bots found down (also those stopped on purpose), or *null* when nobody can say. A bot nobody has looked at yet, or whose folder can't be read, is not named, so an empty list doesn't say that all are up |
| `team.start.goal.state` | `sent`, `none`, *`not_sent`*, *`unknown`*; the last two carry a `reason` |
| a `projects_change`'s `does` | `add`, `remove` |
| a `settings_change`'s, a `projects_change`'s, a `bot_change`'s, a `lead_change`'s or an `off_change`'s `state` | `changing`, `done`, `refused`, *`failed`* |
| a project change's `state` | `none` (null in `setup/state` and `overview`), `changing`, `done`, *`failed`*, *`refused`*, *`unknown`* (it can't be read) |
| a project's `copies` | `made`, `missing`, `other`, `waiting` (a change is still making it), *`unknown`* |
| a team's `takes_bot` | `yes`, `needs_lead` (only one that is made to lead), *`telegram`*, *`one_job`*, *`made_another_way`*, *`full`*, *null* (nobody can tell): why the workspace can't add a bot to it |
| a team's `takes_lead` | `yes`, *`one_bot`*, *`made_another_way`*, *`telegram`*, *null* (nobody can tell): why the workspace can't let another bot run it |
| a team's `takes_off` | `yes`, `two_bots` (the one that runs it would be alone), *`one_bot`*, *`made_another_way`*, *null* (nobody can tell): why the workspace can't take a bot off it |
| an `off_change`'s `folder` | null, true, *false* (it was gone already): whether the bot's folder is in its place |
| a team's `editable` | null, *`bot_projects`*, *`not_a_project_team`*, *`team_file_edited`*, *`team_file_elsewhere`* (its file isn't in the folder that the workspace changes): why its projects can't be changed here |
| a project's `why` | null, `github_project`, *`project_has_bar`*: why it can't be taken off here |
| an answer card's `review.state`, `review.verdict` | `found`, *`none`*; `approve`, *`changes`*, *`unclear`*, *null* when there is none |
| a request's `kind` | `merge`, `deploy`, `delete`, *`spend`* |
| `preview_state` | `none`, `ready`, *`preparing`*, *`expired`*, *`failed`*; left out after a launch, and when the plan can't be shown |
| an update's `phase`, and `launch` and `receipt`'s `state` | `quiesce`, `environment`, `restore`, `done`, *`prepare`*, *`git`*, *`publish`*, *`migrate`*, *`commit`*; for `launch` and `receipt` also *`unknown`* |
| `state` and `relation` of an update or a check | `absent`, `recorded`, `updating`, `refused`, *`unavailable`*; `same`, `other` (the computer is behind, or elsewhere), *`ahead`* (the version asked about is an older one the computer already contains), null when nothing is installed |
| `update.kind`, `runner`, `outcome` in a check | `update`, `first_team`, *`start`*, *`addition`* (a team's start); `entered`, `finished`, *`pending`*, *`none`*; null, *`finished`*, *`unfinished`*, *`refused`* |
| `update.bots` in a check, and a bot's `state` there | null ("can't tell", never "none is up") or a list, only when asked for with `bots_version`; `up`, `not_yet`, `failed` |
| `setup`, `interpreter`, `ingress`, `system` in a check | `started`, *`in_use`*, *`untouched`*; `same`, *`changed`*; `exact`, *`differs`*, *`unknown`*; `settled`, `unsettled`, *`optional`* (good enough for an update). All null when nothing is installed; the last two are there only when asked for |
| why an update is refused | `not_prepared`, `already_current`, `update_in_progress`, `no_such_request`, *`existing_installation`*, *`installed_changed`*, *`not_forward`*, *`needs_reset`*, *`edits_pending`* (team files there have edits that aren't in use yet), *`nothing_to_continue`*, *`not_continuable`* |
| `exit` | `0` answered, *`2`* not well formed, `4` refused, *`6`* the computer can't say |

## Handlers that look wrong

Nothing here was changed. Each is worth a decision before a screen depends on it.

1. **Nudges, feedback and answers don't reach the website yet.** The computer answers them. The website's carrier carries only `context`, `send` and `receipt`, and only for messages. The SSH road (`owner_api_stdio.py`) carries those three for messages and answers. The read-only connection the website opens beside a run carries no messages at all.
2. **`team.start.state` stays `running` after a team stops** (see Guesses).
3. **A slow read is HTTP 200** (see How a read says no).
4. **Four wrong questions answer 422, not the documented 400:** `limit=ten`, a `stream` `cursor` or `once` that isn't a number, and `equipment` without `alias`.
5. **A misspelled field is 403 `denied`** on actions and setup, so a screen can't tell its own bug from a lost connection.
6. **A refused `launch` says `effect: not_started` only when** 8 jobs already run, the computer is stopping, or the time ran out before it began. A wrong field has no `effect`, though nothing started, so a screen can't tell it from "unknown".
7. **`channel` leaves out `lineage` when there are no messages.** By the code, `tasks` also leaves out `task_page` and `issues_truncated` for a team with no recorded identity; no example shows it.
8. **A thread's `delivered` is true for a message that arrived cut short or changed.** It only means a send was recorded.
9. **Approvals are uneven on task cards.** On a card in `tasks`, `permission_pending` is missing, not 0, when there was never a request (`tasks/ID` always has it), and `attention_since` is null when only an approval waits.
10. **Raw JSON in text fields.** A report's `body`, an event's `detail` and a search `snip` of a report. `body_words` is the readable one.
11. **A team that is starting looks broken, then refused.** `context` answers 503 and then 403 `denied` until the start allows messages. The 409 `messages_pending`, made for this moment, is only given after the older guided setup.
12. **`message` differs from the other kinds.** Its `context` refuses a `kind`, and its times may lack a time zone.
13. **A `stream` opened with no cursor while the records can't be read** starts from the first record ever written, not from now.
14. **The website's update run doesn't go on with a failed start.** It goes on with updates only, and answers `finishing`. Setup's `update-continue`, and `host update continue` on the computer, work.

## Change an answer

Change the handler, write the examples again and read the diff:

```bash
FRONT_END_CONTRACT_WRITE=1 pytest tests/test_front_end_contract.py
```

The tests write the same files, so run them in one process, never side by side (no `-n`). Only the cases whose
answer changed are written. The words stay as they are; write them for a new case, or
a second check fails. The by-hand cases follow the website at `07966110`, and nothing checks them.

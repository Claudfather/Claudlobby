# Front-end contract

What a browser may ask a computer, and what comes back, with an example of every answer. Build a
screen on the examples first and connect it later.

- **The examples:** [`tests/fixtures/front_end_contract/`](../../tests/fixtures/front_end_contract/), one JSON file for each thing you can ask.
- **What keeps them true:** [`tests/test_front_end_contract.py`](../../tests/test_front_end_contract.py) asks the real handlers and fails when an answer stops matching its example.
- **Getting a session:** connecting, renewing and signing out are in [Connected read sessions](owner-connected-read.md) and are not repeated here.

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

- `answer` is the whole body the handler sent. `text` stands in for it when the body is not JSON.
- `cut` says what was left out of a long answer. Nothing else is shortened.
- The test compares values exactly, with a few exceptions it checks only for being there: `remediation`, `msg`, `query_diagnostic`, `pid` and the counts of the computer's own records (`latest_seq`, `ingest_seq`, `last_ingest_seq`). Expect other values there.
- `by_hand` marks a case no handler can give, such as a computer that is off, and says why.
- A run has `cards` (the questions the computer put to the person) and then `answer` or `refused`. An update has `exit`, its command's exit code.
- Every example was taken at 2027-01-15 08:00 UTC. Ids are counted (`…0001`, `…0002`), and the same id in one setup is the same thing. Sam, the web-app team and its work are invented.

## The cases every screen needs

| Case | Example |
| --- | --- |
| Nothing yet | `no-team-yet` and `a-team-with-no-work-yet` in `reads/*`; `a-new-computer` in `setup/state` |
| The computer doesn't answer | `the-computer-does-not-answer` in `reads/refusals`, `actions/message` and `setup/state`; `offline` and `failed` in `runs/check` |
| The computer answers but can't read its records | `the-records-are-slow` and `the-records-cannot-be-read` in `reads/refusals` |
| A message nobody can account for | `unknown` and `no-answer-after-it-started` in `actions/message` |
| A failed task | `failed` in `reads/task`; the "Publish the site" card in `reads/tasks` |
| A stopped bot, a stopped team | the reviewer in `reads/presence`; `a-team-that-stopped` in `setup/state` |
| A waiting question | `question` in `reads/task`; "List the shop's opening hours" in `reads/tasks` |
| A waiting approval | `two-wait` in `setup/requests`; `approval` in `reads/task`; the card in `runs/answer` |

Four rules follow from them:

1. **No answer is not an empty answer.** Keep the last answer on screen with its time. Never turn silence into "no tasks" or "stopped".
2. **"Unknown" is never "failed".** Offer another look, never an automatic second send.
3. **A yes, the bot hearing it, and the work being done are three facts.** `answered` is the first, `notified` the second, the task's own state the third.
4. **Bots' words are only ever text.** Bodies, titles, reports, `lead_words`, review text and search pieces can hold anything. Never put them in a page as HTML.

## Reads

`GET /api/owner/connected/read/NAME`, with the session's token. Reads change nothing. Each has 15
seconds, 10 of them for the records. 8 run at once on a computer; the ninth gets a 503.
`fleet` left out, empty or `all` means the whole computer, except where the table says otherwise. A `limit`
out of range becomes the nearest one allowed. `stream` stays open, so only opening it has the 15 seconds and
the place among the 8.

| Read | Takes | Limits | The same on the command line |
| --- | --- | --- | --- |
| `summary` | nothing | counts nothing: `counts` is null | `plane status --json` |
| `overview` | nothing | one row for each team | none; `fleet list` and `fleet status` come nearest |
| `fleets` | nothing | none | `fleet list` |
| `channel` | `fleet`, `limit` | 120 messages; 1 to 500; no next page; the last 10 check-ins | `message list`, `message show`; `checkin list` |
| `tasks` | `fleet`, `cursor` | 200 on a page, then `task_page.next_cursor`; 50 issues | `task list --state all` |
| `tasks/ID` | `fleet`, required | 100 assignments with 100 events each, 500 events, 100 issues, 8 report messages, 2 MiB | `task show ID` |
| `identities` | `fleet` | 200, last seen first, no next page | none; `plane registry` comes nearest |
| `inventory` | `fleet` | none | `plane registry --type bot`, `project` or `library_item` |
| `equipment` | `alias`, required | one bot | `plane registry --show ALIAS`, `--history ALIAS` |
| `org` | `fleet`; without it, the first team by name | one team | `fleet show` |
| `utilization` | `fleet` | 7 days | `fleet utilization` |
| `search` | `q`, `fleet`, `limit` | 50; 1 to 200 | none |
| `presence` | `fleet` | none | `fleet status`, `bot status BOT` |
| `trust` | nothing | 5 reasons | `plane doctor --json` |
| `stream` | `cursor`, `once` | 500 rows at a time, looked for each second | none |
| `grid` | `fleet`, `focus` | 2,000 lines of one terminal | none |

Commands start with `claudlobby`. Most share the records and not the exact shape.

> **Don't build on `grid`.** It carries the raw text of bots' terminals, which can hold anything, and it is meant to go. Use `presence` to say whether a bot is up.

**Coming, and not in the examples yet:**

- [Pull request 3623](https://github.com/Claudfather/Claudlobby/pull/3623) adds `recheck` to a message in `channel`, only when the message is the computer asking the lead for an update on a late task. Its `state` is `sent`, `not_sent` or `unknown`.
- [Pull request 3622](https://github.com/Claudfather/Claudlobby/pull/3622) adds the words for two more Claude model families to the `team` operation and the card that starts a team. Until then a model the computer has no words for reads "Claude".

### How a read says no

Look at the HTTP status, then at `state`. A `state` other than `ok` can come with status 200.

| Status | `state` | Means |
| --- | --- | --- |
| none | | The computer didn't answer. |
| 200 | `ok` | `data` is the answer, and may be empty. |
| 200 | `idle` | Nothing is recorded for that bot or team. It does not mean a resting bot. |
| 200 | `unknown`, `not_found`, `invalid` | No such team, no such task, or a page cursor that lapsed. |
| 200 | `unreadable` | The records took too long. Asking again may work. `presence` still sends `data` then, with `recorded_unavailable: true`. |
| 200 or 503 | `unavailable` | The answer can't be given now. |
| 400 | `invalid_request` | A read or a query key that doesn't exist. |
| 422 | no `state`, only `detail` | A number that isn't one, or `equipment` without `alias`. |
| 403 | `denied` | No session, or another website. Connect again. |
| 405 | `denied` | Not a GET. |

`remediation` is written for an operator, and some of it names commands that are gone. Write your own words.

## Actions

`POST /api/owner/connected/actions/STEP`, JSON up to 32 KiB, with exactly the fields in the examples.

| Kind | Steps | Who gets it | Works from the website today |
| --- | --- | --- | --- |
| `message` | `context`, `send`, `receipt` | any bot `context` lists, 100 at most | yes |
| `nudge` | `context`, `prepare`, `send`, `receipt` | the lead, about an open task still with the same bot | **no** |
| `feedback` | the same four | the lead, about any task, finished ones too | **no** |

1. `context` says who can get one and gives `scope`. Send `scope` back exactly as it came.
2. For a nudge or feedback, `prepare` gives `semantic_sha256`, which the next two steps carry.
3. `send` takes 1 to 2,000 characters and a `request_id` you make. Make one for each press and keep it. Allow 45 seconds; every other step has 15.
4. `receipt` takes the same fields without the words, and can be asked again and again.

| `status` | Say | Then |
| --- | --- | --- |
| `delivered` | delivered | done |
| `recorded` | sent | ask for the receipt again later |
| `unknown` | not sure it arrived | ask for the receipt; the person decides whether to write again |

**A refused `send`:** with `"effect":"not_started"` nothing was sent. Without it, a 403 or 503 on `send`
means "unknown": ask for the receipt with the same `request_id`. A second `send` under a new id could
say it twice. The same id with other words sends nothing and answers `unknown`.

**Permission:** messages are allowed when a team's start finishes. Until then `context` answers 403
`denied`, the same as a team nobody allowed, so look at `team.start.state` in `setup/state` before saying
"not allowed". The 409 `messages_pending` comes only from the older guided setup.

Nudges and feedback are allowed only in the computer's terminal, with `claudlobby host owner allow-actions`.
`claudlobby request show REQUEST_ID` is the receipt there;
`message send`, `task nudge` and `task feedback` send.

## Setup operations

`POST /api/owner/connected/setup/OPERATION`, with exactly the fields listed. 15 seconds unless the table
says otherwise. Answers are at most 128 KiB, and 512 KiB for `instructions`.

| Operation | Takes | Limits | The same on the command line |
| --- | --- | --- | --- |
| `state` | `{}` | `requests_waiting` stops at 99 | `host status` |
| `requests` | `{}` | 20, newest first, then `more` | `task permission list` |
| `projects` | `{}` | 20 a team; 50 repositories, then `more`; copies are looked at for 2 seconds | `project list` |
| `team` | `{}` | only before any team exists | none |
| `instructions` | `bot` | 256 KiB, else `too_long: true` | none |
| `signin-begin`, `signin-status`, `signin-cancel` | `generation`, `attempt_id` | begin within 15 minutes of the approval, 25 in all; 10 tries, one at a time | none |
| `signin-code` | those and `code` | 2,305 characters | none |
| `context` | `{}` | | `host owner setup-status` |
| `preview` | `generation`, `goal` | goal 2,000 characters; 90 seconds; good for 10 minutes | `fleet setup` |
| `launch` | `generation`, `request_id`, `config_fingerprint`, `source_revision` | 45 seconds | `host update status` |
| `receipt` | the same four | | `host update status` |

The first five need only a session. The sign-in operations need the approval a link run makes. The last
four belong to the older guided setup, and new screens start a team with a team run instead.

**How they say no:** 403 `denied` for everything from a missing session to a misspelled field, 404 for an
operation that doesn't exist, 503 `unavailable` when the computer can't say. No reason is given, so
check lengths and names before sending. Two 503s are ordinary: `context` with nothing approved, and
`projects` before the first team.

**After a yes, watch `state`.** `team.start.state` goes from `launching` to `goal_unsent`, or to `unfinished`
when there was no goal. Both mean the team is up and one more team run finishes the start; then it is
`running`. Only `failed` is an ending, and `planning` and `planned` come before the yes. `team.projects_change.state`
goes from `changing` to `done`, `failed` or `refused`. An approval in `requests` holds no reason, scope or
review: those are only on the card of an answer run.

## Runs

What the session may not do, the person starts with a press, and the website's page runs it over its own
connection. These are the six in the website's `lib/workspace-runs.ts`.

| Run | Carries | Does | A tab may press |
| --- | --- | --- | --- |
| `link` | nothing | Asks to install Claude if it is missing, then to link it. `setup/signin-*` does the rest. | every 30 seconds, 3 in 10 minutes, shared with `update` and `team` |
| `team` | `goal`, or nothing | Starts the first team. The next one sends its goal. | the same three |
| `update` | nothing | Updates the computer, or goes on with an update that stopped. | the same three |
| `check` | nothing | Reads how an update stands. Only the page starts it. | every 20 seconds, 10 in 10 minutes |
| `answer` | `permission_id`, `decision` | Records a yes or a "not yet" to one approval. | every 10 seconds, 10 in 10 minutes |
| `project` | `intent`, `fleet`, `name` | Adds, starts or takes off a project. Every bot on the computer restarts. | every 30 seconds, 5 in 10 minutes |

- **Asking and hearing back.** The view and the page swap two small messages. Both, with every ending and every reason, are in `what-the-page-is-asked-and-says` in the file of each run a person can press. `runs/check` has `the-page-stops-the-run`.
- **Endings:** `approved`, `declined`, `timed_out`, `refused` (the only one with a `reason`) and `stopped`. `approved` means the person said yes and the computer took it, not that the work is done.
- **Cards** come from the computer and say what the yes is for. A card with `expires_at` is good for 10 minutes. Show all of it, and take the yes from a real click.
- **Time:** the page gives a computer 60 seconds to answer, a step 6 minutes, Claude's install 11 minutes and an update 22 minutes.
- `link`, `team`, `answer` and `project` work on Linux computers only. A Mac refuses with `not_here`.
- **On the command line:** `host update status`, `host update apply` and `host update continue` match `check` and `update`, `fleet setup` starts a team, and `task permission approve` or `decline` answers an approval (`task permission show` gives what they need). No command matches `link` or `project`.

## Guesses

Most fields are records: somebody did something and it was written down. The ones below are worked out,
or are one look at something that moves. Every example file lists its own under `guesses`.

| Field | What it really is |
| --- | --- |
| `presence`, and the counts made from it | The last heartbeat and a look at the terminal. `down` can't tell stopped from crashed. |
| `team.start.live` | A look at the terminals. `team.start.state: running` only means the start finished. |
| `provider.state: linked` | A sign-in line is saved. Nobody checked that Claude still takes it. |
| `attention`, `attention_reason`, `stale_tier`, `overdue` | Rules over times. Only `escalated` and `permission_pending` wait for the person. |
| `expected_by` | The team's own setting, 24 hours unless its file says otherwise, when nobody set a time. It can be empty. Nothing says which. |
| `default` team | The one with the newest message. Nobody chose it. |
| `delivery` | Sent and received words compared. `unconfirmed` is missing proof. |
| a thread's task | Found by following replies back. |
| busy percentages, `idle_since` | Added up from heartbeats. |
| `review.verdict` | Read off the first line of the reviewer's report. |
| `copies` | A look at the bot's own folder, at that moment. |
| `bots` counts | They include names nobody declared. |
| `answerable` | True when asked. The answer run checks again. |
| `requests_waiting: 0`, `teams: 0` | Also what comes when they can't be read. |

## Every value a screen can meet

A plain value is in the examples. One in *italics* is not: it comes from the code, and a screen needs words for
it too. Treat a value you don't know as "can't tell", never as an error.

| Field | Values |
| --- | --- |
| a task's `state` | `queued`, `assigned`, `active`, `blocked`, `completed`, `failed`, `cancelled` |
| an assignment's `state` | `assigned`, `active`, `blocked`, `closed` |
| `attention_reason`, for the person | `escalated` (a question), `permission_pending` (an approval) |
| `attention_reason`, for information | `overdue`, `blocked_waiting`, *`permission_unavailable`* (approvals can't be read), *`send_failed`*, *`never_activated`* (sent, and the bot didn't start), *`nudged`* (pushed, and still quiet), *`stale_task`* (no word for hours) |
| `delivery` | `delivered`, `unconfirmed`, `truncated`, `altered`, or null when nothing was sent to a terminal |
| `delivery_state` | words for those; also *"Waiting — teammate restarting"* with `unconfirmed` |
| `presence` | `working`, `idle`, `down`, `unknown`, *`stale`*, *`sampling`* (not looked at yet) |
| `provider.state`, `provider.link` | `linked`, `not_linked`; `available`, `not_here` |
| a sign-in's `state` | `starting`, `waiting`, `connected`, `cancelled`, *`needs_attention`*, *`unknown`* |
| `team.state` | `none`, `launch_unfinished` (a start or a change is under way, or stopped before its end), *`approved`* (the older guided setup only) |
| `team.start.state` | `none`, `planning`, `planned`, `launching`, `goal_unsent`, `unfinished`, `running`, `failed` |
| `team.start.live` | `up`, `down`, *`sampling`*, *`unknown`* |
| `team.start.goal.state` | `sent`, `none`, *`not_sent`*, *`unknown`*; the last two carry a `reason` |
| a project change's `state` | `none` (null in `setup/state`), `changing`, `done`, *`failed`*, *`refused`* |
| a project's `copies` | `made`, `missing`, `other`, *`waiting`*, *`unknown`* |
| a team's `editable` | null, *`bot_projects`*, *`not_a_project_team`*, *`team_file_edited`*: why its projects can't be changed here |
| a project's `why` | null, `github_project`, *`project_has_bar`*: why it can't be taken off here |
| a request's `kind` | `merge`, `deploy`, *`spend`*, *`delete`* |
| `preview_state` | `none`, `ready`, *`preparing`*, *`expired`*, *`failed`* |
| an update's `phase`, and `launch` and `receipt`'s `state` | `quiesce`, `environment`, `done`, *`prepare`*, *`git`*, *`publish`*, *`migrate`*, *`commit`*, *`restore`* |

## Handlers that look wrong

Nothing here was changed. Each is worth a decision before a screen depends on it.

1. **Nudges and feedback don't reach the website.** The computer answers them. The website's carrier and the SSH road (`owner_api_stdio.py`) carry only `context`, `send` and `receipt`, and only for messages. The read-only view the website opens beside a run carries no messages at all.
2. **`team.start.state` stays `running` after a team stops** (see Guesses).
3. **`setup/state` can't say "couldn't read"** (see Guesses), and `requests` leaves an unreadable team out without a word.
4. **A slow read is HTTP 200** (see How a read says no).
5. **Four wrong questions answer 422, not the documented 400:** `limit=ten`, a `stream` `cursor` or `once` that isn't a number, and `equipment` without `alias`.
6. **A misspelled field is 403 `denied`** on actions and setup, so a screen can't tell its own bug from a lost connection.
7. **A refused `launch` has no `effect`,** except when 8 jobs already run or the computer is stopping. So a screen can't tell "nothing started" from "unknown". `send` has it.
8. **`channel` leaves out `lineage` when there are no messages.** By the code, `tasks` also leaves out `task_page` and `issues_truncated` for a team with no recorded identity; no example shows it.
9. **A thread's `delivered` is true for a message that arrived cut short or changed.** It only means a send was recorded.
10. **Approvals are uneven on task cards.** `permission_pending` is missing, not 0, when there was never a request, and `attention_since` is null when only an approval waits.
11. **Raw JSON in text fields.** A report's `body`, an event's `detail` and a search `snip` of a report. `body_words` is the readable one.
12. **Old advice.** The `remediation` in `equipment` and `org` names commands that are gone.
13. **A team that is starting looks refused.** `context` answers 403 `denied` until the start finishes. The 409 `messages_pending` made for this moment is only given after the older guided setup.
14. **A team's 21st project is left out of `projects` without a sign.** `more` counts only the computer's repositories.
15. **`message` differs from the other two.** Its `context` refuses a `kind`, and its times may lack a time zone.

### Out of date in Connected read sessions

- The parts read's example lacks `team.requests_waiting` and `team.projects_change`.
- The first-team profile is `first-team-setup-v2`, version 2, not `-v1`.
- The starter team comes from the `project-team` template, not `local-project`.
- It says the browser carrier's read-only list refuses `team` and `instructions`. The website's list (`roomsOperation`) carries both. The view itself does refuse them, and every other setup call, on a read-only connection.

## Change an answer

Change the handler, write the examples again and read the diff:

```bash
FRONT_END_CONTRACT_WRITE=1 pytest tests/test_front_end_contract.py
```

Only the cases whose answer changed are written. The words stay as they are; write them for a new case, or
a second check fails. The by-hand cases follow the website at `07966110`, and nothing checks them.

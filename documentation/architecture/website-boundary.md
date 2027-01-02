# Claudlobby and the website

Claudlobby runs the team on the owner's computer. Claudfather.ai is the website: the
public pages, the account and every screen a person uses. The line between them:

- **The website owns every screen.** Claudlobby serves no page and never adds one.
- **Claudlobby owns what happens:** the bots, the commands, the records and the rules.
  It publishes one list of what a screen can read and do, the
  [front-end contract](front-end-contract.md), with an example of every answer.

**One window is the exception: the one that takes a key.** A person types or pastes a key there, and it goes from their
browser straight to their computer, so no page of the website can read it. The computer serves that window itself, and the
website only opens it. At the computer's own screen `connector keys set --window` opens it too. No other secret and no other
screen has a page here ([how it opens](front-end-contract.md#the-window-that-takes-a-key)).

**The same window takes the key that GitHub hands over** when a person gives a team a GitHub App of its own. The person
confirms the App on GitHub's own page, and their computer fetches its key from GitHub itself. No page has that key at any time,
neither the website's nor the window's ([how it goes](front-end-contract.md#the-same-window-for-a-github-app)).

Every action a screen offers is one from that list, the same one a person could type.
Each computer keeps its own records; the browser combines them. Running Claudlobby from
the command line needs no website account.

## Ownership

| Capability | Owner |
| --- | --- |
| Every screen: its layout, words, styles and code in the browser | Website |
| Product pages, Google login, account sessions and workspace membership | Website |
| Saved computer names and exact HTTPS addresses | Website navigation metadata; saving an address does not connect or authorize a host |
| Fleet configuration, identities, project wiring, permissions and supervision | Claudlobby on the host |
| Tasks, assignments, conversations, results and delivery receipts | The host's canonical Plane records and existing command owners |
| What a screen can read and do, and the example of every answer | Claudlobby's [front-end contract](front-end-contract.md) |
| Local owner pairing, workspace approval, host sessions and action grants | Claudlobby's host authority |
| Installation, release selection, configuration staging and activation | Claudlobby's existing setup and lifecycle owners |
| Runtime provider credentials and native provider sign-in | The host and provider; never an account cookie or a field in a website task store |

The website repository has two deployment roots: the account/public site and the
workspace app on its own origin. Neither runs agents or keeps a copy of a computer's
records.

## Connecting and acting

The website issues purpose-specific statements about current account/workspace
context. Its workspace app reads fresh account metadata and connects from the
browser directly to each saved private host. Website servers never fetch a
saved private address or proxy operational records.

Each host independently verifies the native owner and its local workspace
binding. Local approval cannot be replaced by Google login, a signed website
statement, a saved address or network reachability. Messages, task nudges and
feedback each require their existing local grant in addition to a valid host
session. Reads alone confer no action permission.

The guided setup's team card (`allow_setup`) can carry a messages mark. Then it
also lets the person message that one team from the website after a healthy
Launch, under the name chosen on the card. Who the person is stays the bound
website account; the name is only a label the team reads. The approval is
still local and revocable (`host owner revoke-setup` before the finish,
`host owner revoke-messages` after it), and the website signs nothing new.
One message, the setup goal, is sent once by the computer's setup finish, started by the setup page or by the computer itself after Launch, on the team card's local approval, without a session; it is recorded as such.
Its receipt carries the provenance `{"carrier": "setup_finish"}`, never a
connected session's.

The owner commands' rule: Owner changes require an interactive operator terminal, or the setup guide with its page's approvals. One exception: the finish of a Launch whose team card was approved with the messages mark may run without a terminal. It applies only what that card approved (messages on for that team under the card's name, and the card's goal sent once to the lead) and asks for nothing else.
The terminal and the operator gate stop accidents, not this account's own processes: any of them may start that one finish, and what it does is fixed by the stored card, once, re-checked as it acts.

The guide's cards travel over the computer's Tailscale connection, not in a
website session, and carry no website-signed statement. Core cannot tell which
website account a setup page is signed into: whoever can act as the computer's
Tailscale user already reaches the guide's cards, so the team card's name is an
accident boundary, like the operator terminal. The browser side must fill the
card's name only for the account the computer is bound to. Core refuses an answer
to the marked team card that carries no name (`invalid_request`). It refuses the finish only when the binding the approval pinned has
changed (a re-pair or re-bind); it cannot refuse a different account on the
same binding.

A screen keeps which computer each target belongs to, and the original request
receipt, across navigation and uncertain outcomes. Inspecting a receipt does
not resend a request. Recorded, delivered and completed work remain different
outcomes. A host losing admission must not move a draft or action to another
host; another independently admitted host can remain usable.

Detailed contracts live in [owner access and actions](observable-plane.md),
[local workspace approval](owner-workspace.md) and
[connected sessions](owner-connected-read.md).
A managed Mac is reached over the person's SSH connection instead of HTTPS; its
source contract, including the saved-reference `transport` field, is in
[owner operations over a Mac SSH connection](owner-ssh-carrier.md).
The reciprocal [website and host contract](https://github.com/Claudfather/claudfather.ai/blob/main/documentation/architecture/host-contract.md)
describes the account and document handoff side.

### The computer run's start card

`start_workspace` is the computer run's last card. Its scope names who the start is for, from the computer's own
records and under the keys the earlier cards use: `principal` and `host_uid` as `pair_owner` has them, and
`workspace_id`, `app_user_id`, `issuer` and `operational_origin` as `bind_workspace` has them (that card names the
owner under the same two keys). `effects` has one line that names the owner, the workspace and the website user. The
other keys list what the start installs. A yes counts for the owner and the link on the card only: when either changes
before the yes, nothing starts and the run ends with `conflict`. Once the computer is paired and linked, the next run
asks again, with the names as they are then. A computer on an older version leaves these seven keys out.

### The computer run's link intent

The computer run (`owner-guide-computer-v1`, prelude word `computer`) can be
asked one of six things more on a started computer, one per run: a team start
([below](#a-team-start)), an answer to a waiting permission request, a stop or a
start of a team, a change of a team or a bot, a project change
([front-end contract](front-end-contract.md)), or a link approval for
Claude sign-ins
([owner-connected-read](owner-connected-read.md#a-link-approval-for-claude-sign-ins)).
The client asks only by sending `link_claude: true`, on the prelude's first line
and on the start; without it both are exactly as before, and the run can ask no
Claude card. On the first line the key is only ever `true`; on the start it is
`true`, `"replace"`, `"signin"` or `"signin_replace"`; the last two are
[a sign-in over the run itself](#a-sign-in-over-the-run-itself), and what follows
here is about the first two. Only the computer run takes it; anything else is
`invalid_request`. A link run sends only the hello, the cards
`install_provider` (only when Claude is missing) and `link_provider`, the state
`provider_installing` (`state`, `platform`, `provider_version`), the result
`link_ready` (`state` and the approval's `generation`, a lowercase UUID) and
error frames with `code`, `state` and `retry` (and `next: inspect_status` for an
install that did not finish). It never sends a pairing or workspace state,
`computer_ready`, `computer_starting` or `start_failed`. The `link_provider`
card carries details only: the sign-in scope, the active source revision and the
approval's two windows in seconds; the words a person reads are the website's.

Before any card the run refuses, in this order: the prelude's own
`revision_differs` (against the active source); the run's own admission
(`installation_changed`, `use_full_guide`); then `not_here` (not Linux for now),
`not_started`, `already_linked`, `signin_live` or `signin_unconfirmed` (the
sign-in lease, probed from the run's own process), `busy` (maintenance or an
update in the way), `credential_present` (an empty sign-in line in `.env`) and
`environment_format` (a `.env` the sign-in cannot read). When two hold at once
the first in this order is the answer. Then the started
computer's operator check, `setup_denied` (the computer has no active owner or
workspace link), the install card and its own refusals
(`provider_install_*`), and the sign-in scope's own refusal. A no or no answer
on the first card is `declined` or `expired` and changes nothing. A yes writes
the approval, whose writer checks the computer again (its refusals end the run
with nothing written; `setup_denied` when the owner or the workspace link is no longer
the one from before the first card), and answers `link_ready`.

**A new sign-in in place of the saved one.** A saved sign-in can end: Claude
turns it down. The start then carries `link_claude: "replace"`, sent only when
the person asked for a new sign-in. `already_linked` and `credential_present`
no longer refuse; every other refusal and its order stay. The `link_provider`
card carries `replaces: true` when there is a saved sign-in, so the page can say
so, and the approval records it. The saved one stays in `.env`, and in use,
until the new one has worked once: the computer asks Claude one short question
with it, and only after an answer does the new `.env` take the old one's place,
in one step. When the question ends, whatever it started is stopped too. When Claude turns the new one down the sign-in ends as
`needs_attention` with `new_signin_refused`; with no answer either way (offline,
overloaded, an account at its limit) it is `new_signin_untested`. Those, a no, a
cancel and a timeout leave the saved one, and so does a `.env` that can't take
the new one: `environment_link` (it is a link, or one file under two names),
`environment_changed` (it changed meanwhile) or `environment_busy` (another
program held it until the sign-in's time was up). `interrupted` can come after the
swap. Bots that are running keep the sign-in they started
with, at work or not. A second replacement, or one during an update, is refused
as any sign-in is. A computer that does not know
the word answers `invalid_request`; it needs an update first.

#### A sign-in over the run itself

With `link_claude: "signin"`, or `"signin_replace"` for a new sign-in in place of the
saved one, one yes is followed by the sign-in on the same line, and the run answers
`claude_linked` (`state`, `generation`) when it is saved. No session takes part: the
sign-in calls refuse such an approval, and the parts read doesn't show it. The
refusals before the card, their order and the install card are the ones above.

**Who can do it.** Whoever may sign in to the computer as its bots' account can link
Claude here. The computer doesn't check which person is on the line. The
`link_provider` card names, from the computer's own records and under the keys the
start card uses, the owner, the workspace and the website user the yes is for
(`principal`, `host_uid`, `workspace_id`, `app_user_id`, `issuer`,
`operational_origin`, `effects`). The yes counts for that owner and that link only:
they are read again before the sign-in begins, before a code is handed to Claude and
before the sign-in is saved. After a change the run ends and nothing is saved.

**`earlier`** on that card is null, or the last such sign-in while its 25 minutes
last: `attempt_id`, `state`, `reason` and `code_sent`. One that is still `starting` or
`waiting` has no code yet, and a yes ends it. One whose code was sent is never ended
by another run, which is refused `signin_live`. `unknown` means that nobody
can tell how it ended, for example because its process was killed.

**After the yes** the run sends states, each when it changes and again at least every
two and a half minutes, so the line is never silent for long:

| State | Carries | Means |
| --- | --- | --- |
| `signin_starting` | | Claude is being asked for its link |
| `signin_waiting` | `url`, `expires_at` | open the link; `expires_at` is the last moment for a code |
| `signin_code_refused` | `reason` | `signin_code_invalid`: not a whole code for this link. `signin_code_unavailable`: no code is taken now. The run goes on |
| `signin_checking` | | a code was sent |
| `signin_ended` | `reason` | this try is over, and another may begin under the same yes |

The page sends `submit_code` (`code`), `new_code` after `signin_ended`, and `cancel`.
A code is never sent back or written down. After 20 refused codes the next one ends
the run: `too_many_codes`. Every refusal of the sign-in itself also carries
`code_sent`: whether Claude was given a code, or null when the computer can't say.

**When the line breaks** before a code, the sign-in ends. After a code the
run is made to go on alone until the sign-in is saved or refused, for two minutes at
most. That is tested with processes and pipes, not yet on a real computer whose
connection broke, so a page promises nothing: it says "Checking what the computer
did". The next run tells: `already_linked`, or `earlier` on its card. For
a replacement, `connected` there means that the new sign-in is in use, and any other
ending but `unknown` that the earlier one still is. Only `cancel` stops a sign-in whose
code was sent, as long as the line can be read (a line the computer doesn't know ends that too), and one saved before the `cancel` answers `claude_linked`.

**An update** ends a sign-in that has no code (`busy`). For one whose code was sent it
waits, those same two minutes at most.

#### Endings after an install

Every ending after the install card installed Claude in this run that writes no
approval is that ending's word prefixed `installed_`, so the page can say Claude
is installed but not linked: `installed_declined` and `installed_expired` (the
link card), `installed_` with the scope's refusal (`unsupported_provider`,
`profile_changed`, `file_binding_changed`, `private_path_changed`), with
`scope_changed`, with a writer refusal (`setup_denied`, `use_full_guide`,
`not_started`, `signin_live`, `signin_unconfirmed`, `setup_source_changed`),
with the channel's own endings (`cancelled`, `disconnected`, `invalid_request`,
`session_closed`, `output_unavailable`, `output_limit`), and
`installed_cancelled` (a signal), `installed_unavailable` and
`installed_internal_error` (any other failure). Without an install in this run
the same endings keep their plain words.

### A team start

Core adds the first team to a started computer
([first-team setup](../first-team-setup.md#a-first-team-on-a-started-computer)).
The team, the goal as its file carries it, the project folder and the card all
come from core's plan. The website never composes a team or rewrites a goal: it
shows the card core returns, and answers it. The parts read's `team.start` and
`revision` let a page say where a start stands
([owner-connected-read](owner-connected-read.md)), and today's guide answers
`use_team_run` on a started computer.

The computer run asks for it only with its team intent
([the contract](../first-team-setup.md#the-computer-runs-team-intent)):
`start_team: true` on the prelude's first line, and on the start an object,
`{"goal": "<text>"}` to start a team or `{}` to send the goal of one whose finish
never sent it. Either may carry `"again": true`, which passes over a failed
start that left only a changed team file (`kept_file` in `team.start`). It never
comes with `link_claude`. The goal is 1 to 2000 code
points, well formed and with no NUL, so this one start may be up to 32,768
bytes, and the relay's input limit must admit it. So may a start with `settings`,
whose card may be up to 131,072 bytes; every other input frame stays
at 16,384. A start with a person's own team (`choices` and `team_id`, and `again` as above), and the card
that answers it, may each be up to 131,072 bytes. The prelude's `start_team: true` is advisory: core acts on the
start's intent alone, so a rule that a connection may not start teams belongs to
the relay. A team run sends only the hello,
one card (`start_team` with a goal, `finish_team` without), the result
`team_starting` or `team_running` (`state` and the start's `request_id`, a
lowercase UUID) and error frames with `code`, `state` and `retry`. Both cards
take the marked answer, which carries `actor_alias`; the finish's must be the
name its card shows. Its longest card line, a 2000-code-point astral goal with
the whole card, is about 28,000 bytes, inside the 32 KiB output line. Core names
every refusal; the order and the words are in the contract. `team_start_failed`
means a start that stopped or failed. When `team.start` has `kept_file`, a run
with `again` starts the team, and its card names the kept file; otherwise the
start goes on by its `request_id` (`update-continue`).

### After a run approves Claude sign-ins

A screen reads the setup state's `provider` object (`link`, `signin`) to know what to
offer, and treats a value it does not know as an unusable answer. After `link_ready` it
sends a new parts read, since one already in flight was sent before the answer, and
begins the sign-in only when that read offers one. Core's answers mean:

- A begin core refuses (403), or one that never reached the computer, did not start. A
  begin whose answer was lost may have started: keep its attempt ID and check it.
- Never have two begins in flight. Before a new begin, check the earlier attempt with its
  own ID and approval. It is over when core says so, refuses the check, names it as ended
  in a parts read, or shows Claude linked.
- An attempt read as `unknown` after a restart is over. A read that names no attempt, or
  another one, says nothing about the earlier one.

### An answer to a waiting request

The computer run's `answer` intent answers one permission request on a started
computer: the start carries `{"permission_id", "decision"}`, the decision
`approve` or `decline`. It is refused `not_here` (not Linux, or over SSH) or
`not_started`, then by the computer's operator gate, then, before any card,
`setup_denied`, `no_team`, `request_gone`, `not_waiting`, `no_alias`,
`request_unreadable`, `branch_moved` or `busy` (`request_unreadable` and
`branch_moved` only for an `approve`). An approval shows one `answer_request`
card built from this computer's records; if anything the plan stood on changes
before it is recorded, it is `preview_lapsed` and nothing is recorded. On its
yes the answer is recorded under the name the team was started with, and the bot
that asked is sent a notice. That name belongs to the person who started the
team: it stays theirs when they pair or link the computer again, and counts for
nobody else. Another person who takes over the computer sees the team's requests and
can't answer them yet (`no_team`).
A no on the open card that carries that name is recorded as a decline in the same
run, also when the branch, its review or the task moved meanwhile; without the name
the card is only closed (`declined`).
A page that can show pictures says so in the start of an `approve`: `"pictures": true` in
`answer`, never `false`. Only then, behind the card of a change (`kind: "merge"`), the same
run sends `picture` frames, since a page that doesn't know them ends its run at the first.
Earlier versions of Claudlobby refuse a start with that key, so a page asks only a computer
whose version takes it. They say how a page of exactly that commit looks, taken by this
computer while the card is open. Each view (`phone`, `desktop`) is a still WebP picture in
base64 pieces, with the page's path, how many other pages the change touches and whether the
page goes on below; or the frame says why there is none: `taking`, `no_page`, `needs_build`,
`no_browser`, `busy` or `failed`. The picture only shows, and it is no proof: a page can
look different to a person later. It is no part of the card, the recorded answer or its
checks, no answer waits for it, and it ends with the answer. One is taken at a time: a
second card gets its own after the first. The frames have 640 KiB of their own beside what
the run itself may say.
A decline asked for from the start shows no card and is recorded the same way. Repeating an answer this
computer already recorded shows no card: it answers `answered` again and resends an unconfirmed notice. The result is
`state: "answered"` with `decision` and `notified`. The run never does the
approved work, and neither reads nor writes a standing grant.

### A project change

The `project` intent makes one change to one team's projects: the start carries
`{"intent", "fleet", "name"}`, the intent `add_project`, `new_project` or
`remove_project`. It is refused `not_here` or `not_started` as above, then by the
computer's operator gate, then by the change's plan, before any card
(`plan_change` in `plane/team_projects.py` lists those refusals in order). The one card, named after the intent, shows the team,
the project and its origin, the team's projects after the change and every bot
that restarts. The yes covers the bots on the card. On it the computer checks that the change still stands,
makes or guards the repository for a new or added project, and dispatches the
reviewed update, answering `projects_changing` with its request ID without
waiting for the restart. Once a repository was made or guarded, a later refusal
is prefixed `ready_` (`change_unconfirmed` is not).

### A team's stop and its start

The `run_team` intent stops one whole team, takes its stop back or starts it again: the start carries
`{"fleet", "do"}`, `do` being `stop`, `stop_now`, `keep` or `start`. It is refused `not_here`
or `not_started` as above, then by the computer's operator gate, then by
`plan_running` in `plane/team_running.py`, which lists those refusals in order. A stop
shows one `stop_team` card that names every bot. Its `decide` carries `now`, whether to
cut the bots off, and the yes covers that team, once: if the owner, the workspace link
or the computer's configuration changed meanwhile, it is `preview_lapsed` and nothing
is stopped or started. The run then calls what `fleet stop` calls, so the stop is on record for
every bot before one is touched. A stop with nothing left to approve, and `keep`, show
no card. The result names what became of each bot. A start shows one `start_again` card
and runs `fleet start` in a process of its own, made to outlive the page's line. While it
is under way, that team's next start shows no card and another team's start is refused. A
stop of that team says on its card that the team is starting. Its yes writes the whole
stop down, ends that process and then stops every bot. A bot stopped after a start's card
was made lapses that card too.

### A team or a bot changed from the workspace

The `settings` intent changes what one team or one of its bots is called, its mission, and a bot's voice and
model: the start carries `{"fleet", "target", "set"}`, `target` being `team` or `bot:NAME` and `set` one or more of
those four. It is refused `not_here` or `not_started` as above, then by the computer's operator gate, then by
`plan_settings` in `plane/team_settings.py`, which lists those refusals in order. Its one card, `change_settings`,
shows every field before and after and every bot that restarts, with what it is at; the others keep running
(`stays_up.py`). On its yes the computer dispatches
one reviewed update for all of them (`settings_edit.py`) and answers `settings_changing` with its request ID
without waiting for the bots. A bot that the card doesn't name never restarts for it. That update changes those lines of the team file and what follows from them in the
bots' own instructions and starts; a difference in what a bot may do ends it. The `overview` read tells each team's
mission and where a change stands.

### One more bot from the workspace

The `add_bot` intent adds one bot to a team that runs already: the start carries `{"fleet", "bot"}`, the bot chosen as for a
new team, and `project` where the person names the team's first one. It is refused as the `settings` intent is, then by `plan_bot` in `plane/team_bot.py`, which lists those refusals in
order. Its one card, `add_bot`, says who the bot is, what it may do and asks first, what another bot may do because of
it, the first project if the team gets one, and every bot that restarts. On its yes the computer makes that project, dispatches
one reviewed update (`bot_edit.py`) and answers `bot_joining` with its request ID. The team file gains what `bot add` writes for
that bot (`bot_add.splice_bot`). A chief of staff or another bot that is made to lead, when it worked alone, and the website team
also get the rules for sharing the work: their file comes out as if the bot had been there from the start (`OneMore.grown`). So
does that of any other bot that worked alone, and there the new bot leads: only one that is made to lead can join it. What every bot may do is worked out for the card and again before anything stops: a difference that
the card had no words for ends it. The `overview` read tells whether a team takes a bot, and where one that joins stands.

### Another lead from the workspace

The `set_lead` intent lets another bot of a team that runs already lead it: the start carries `{"fleet", "lead"}`. It is refused as
the `settings` intent is, then by `plan_lead` in `plane/team_lead.py`, which lists those refusals in order. Its one card, `set_lead`,
says what the lead does from then on, what each of the two bots may do more or no longer, how much work is open, which approved
requests the new lead has to ask for again, and every bot that restarts. On its yes the computer dispatches one reviewed update
(`lead_edit.py`) and answers `lead_changing` with its request ID. The team file comes out as if the team had been made with
this lead (`team_from_choices.led_by`). What every bot may do is worked out for the card and again before anything stops: a rule
that no line of the card stands for ends it. The `overview` read tells whether another bot can run a team, and where such a change stands.

### A bot leaves a team from the workspace

The `take_off` intent takes one bot off a team whose bots are all stopped: the start carries `{"fleet", "bot"}`. It is refused as the
`settings` intent is, then by `plan_off` in `plane/team_off.py`, which lists those refusals in order. Its one card, `take_off`, says what the
team lacks without the bot, how much of its work is open, what stays on the computer, which unused approvals are taken back, and which
bots of other teams restart. On its yes the computer dispatches one reviewed update (`off_edit.py`) and answers `bot_leaving` with its
request ID. The team file comes out as if the team had been made without the bot (`team_from_choices.without`), its folder and its keys
go to a place of their own (`bot_left.py`), and no bot of the team can be started until the change is through. What every bot may do is
worked out for the card and again before anything stops: a rule that no line of the card stands for ends it. The `overview` read tells
whether a bot can be taken off a team, and where such a change stands.

### Answers for a running team from the workspace

The `allow_answers` intent lets the connected person answer the questions of one team's bots from the website: the start carries
`{"fleet"}`. It is for a team whose start allowed messages alone. It is refused `not_here` and `not_started`, then by the started
computer's operator gate, then by `plan_answers` in `plane/answers_allow.py`, which lists those refusals in order. Its one card,
`allow_answers`, names the team, the name the person has there, and the owner, workspace and website user whose permission it is,
and says what a bot makes of an answer and how long it lasts. Its yes carries that name, as a team's start does. The permission is
then written for the person that
the team's permission for messages holds, in one transaction with the check that the owner, the link, the committed configuration
and that permission are still what the card stood on; the answer is `answers_allowed`. Nobody is registered, no update is
dispatched and no bot restarts. Where answers are allowed already there is no card. No intent takes the permission back:
`host owner revoke-answers --target-fleet NAME` does, at the computer, with the team's name.

Each of these intents may be the first guide a page sends to a started computer
([intent-first](owner-ssh-carrier.md#the-computer-run)).

## Setup, availability and current limits

[Getting started](../getting-started.md) owns the installed-release path.
The website must consume supported core setup/readiness operations as guided
team creation is completed. It must not introduce its own installer, activation
queue, credential fallback or operational completion flag. Core release assembly
does not select a release or activate a fleet; configuration activation remains
a separate consequential operation.

A website outage does not stop host supervision or erase host records; the command
line keeps working. Removing a saved website address changes navigation only; revoke host authority
through the host's local controls when that is intended.

Connected access covers approved existing-host reads and separately
granted actions. A published website is not proof of a working account-to-host journey.
Same-site distinct HTTPS website and workspace-app origins, real Google configuration,
Tailscale/browser permissions and actual host acceptance remain deployment
requirements. Fresh-host installation, website-guided creation and launch of a
new team, and its verified GitHub connection remain unfinished product work.
The separately labelled public demo uses synthetic data and cannot prove any
of those capabilities.
